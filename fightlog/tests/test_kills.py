"""Which killmails a fight gets: when zKillboard is asked again, and whose kill is whose after a split."""

import heapq
import itertools
import re
from collections import Counter
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest import mock

import requests
from celery.exceptions import Retry

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils.dateparse import parse_datetime

from fightlog import app_settings, tasks
from fightlog.locks import LockBusy, cache_lock
from fightlog.models import CombatLog, Engagement, Fight, FightKillmail
from fightlog.services import curation, deletion, ingest, zkb
from fightlog.services.analysis import kills_for
from fightlog.services.fights import bump_versions
from fightlog.services.rebuild import rebuild_fight

from .test_deletion import combat_log
from .utils import ALL_PERMS, FIVE_LOGS, FakeEsi, fixture_bytes, fixture_filename, fleet_owner, offline, zkill_data

HOLE, OTHER_HOLE = 31001176, 31002133
RIFTER = 587
ENTITIES = {"allianceID": "alliance_id", "corporationID": "corporation_id", "characterID": "character_id"}
CORE, RELATED = FightKillmail.Role.CORE, FightKillmail.Role.RELATED


def at(clock: str, day: int = 25) -> datetime:
    """A time of the reference evening, from "20:19" or "20:19:05"."""
    return datetime.fromisoformat(f"2026-10-{day} {clock}").replace(tzinfo=dt_timezone.utc)


def killmail(killmail_id: int, clock: str, victim: int, *attackers: int, system: int = HOLE) -> dict:
    """What zKillboard returns for a kill worth ``killmail_id`` ISK. Pilots are given by number."""
    return {
        "killmail_id": killmail_id,
        "killmail_time": f"{at(clock):%Y-%m-%dT%H:%M:%SZ}",
        "solar_system_id": system,
        "victim": {"character_id": 90000000 + victim, "ship_type_id": RIFTER},
        "attackers": [{"character_id": 90000000 + a, "damage_done": 10} for a in attackers],
        "zkb": {"hash": "x", "totalValue": killmail_id},
    }


class Evening:
    """Runs the queued tasks in order on a fake clock, with the real queue-once locks.

    zKillboard answers by entity and age, and only knows a kill once it has been posted.
    """

    def __init__(self, case: TestCase, now: datetime, killmails: list[dict]):
        self.case, self.now, self.killmails = case, now, killmails
        self.posted_after = {}  # killmail ID → how long it took to reach zKillboard, else 5 minutes
        self.on_request = None  # called once, in the middle of the next check
        self.queue, self.order, self.ran = [], itertools.count(), []
        self._link_fight = zkb.link_fight

    def zkb_get(self, path: str) -> list[dict]:
        if self.on_request:
            hook, self.on_request = self.on_request, None
            hook()
        entity, entity_id, past, page = re.match(r"(\w+)/(\d+)/(?:pastSeconds/(\d+)|.*)/page/(\d+)$", path).groups()
        found = []
        for km in self.killmails:
            age = self.now - parse_datetime(km["killmail_time"])
            if age < self.posted_after.get(km["killmail_id"], timedelta(minutes=5)):
                continue
            if past and age.total_seconds() > int(past):
                continue
            if entity == "solarSystemID":
                involved = {km["solar_system_id"]}
            else:
                involved = {pilot.get(ENTITIES[entity]) for pilot in [km["victim"], *km["attackers"]]}
            if int(entity_id) in involved:
                found.append(km)
        return found if page == "1" else []

    def _enqueue(self, task, args=None, kwargs=None, countdown=None, eta=None, retries=0, **_options):
        due = eta or self.now + timedelta(seconds=countdown or 0)
        heapq.heappush(self.queue, (due, next(self.order), task, tuple(args or ()), retries))

    def link_fight(self, fight: Fight) -> int:
        when, name, _ = self.ran[-1]
        if name == "link_old_fights":  # it picks a fight itself: record which
            self.ran[-1] = (when, name, (fight.pk,))
        return self._link_fight(fight)

    @contextmanager
    def active(self):
        def enqueue(task, *args, **kwargs):
            self._enqueue(task, *args, **kwargs)

        with ExitStack() as stack:
            stack.enter_context(FakeEsi().patched())
            stack.enter_context(mock.patch.object(zkb, "zkb_get", self.zkb_get))
            stack.enter_context(mock.patch.object(zkb, "link_fight", self.link_fight))
            stack.enter_context(mock.patch.object(app_settings, "FIGHTLOG_ZKB_ENABLED", True))
            stack.enter_context(mock.patch("django.utils.timezone.now", lambda: self.now))
            stack.enter_context(mock.patch("celery.app.task.Task.apply_async", enqueue))
            # What waits for a commit is always a task to queue, and nothing runs before the next run_next().
            stack.enter_context(mock.patch("django.db.transaction.on_commit", lambda func, **_kwargs: func()))
            yield self

    def upload(self, name: str, data: bytes) -> None:
        response = self.case.client.post(
            reverse("fightlog:api_upload"), {"file": SimpleUploadedFile(fixture_filename(name), data)}
        )
        self.case.assertEqual(response.status_code, 200, response.content)

    def edit(self, fight: Fight, action: str, **data) -> None:
        self.case.client.post(reverse("fightlog:edit", args=[fight.pk, action]), data)

    def run_next(self) -> None:
        """What a worker does with the next task: the queue-once lock is held until it ends, unless it retries."""
        due, _, task, args, retries = heapq.heappop(self.queue)
        self.now = max(self.now, due)
        self.ran.append((self.now, task.name.rsplit(".", 1)[1], args))
        if task.unlock_before_run():
            task.once_backend.clear_lock(task.get_key(args))
        task.push_request(args=args, kwargs={}, retries=retries, called_directly=False, is_eager=False, id="x")
        retried = False
        try:
            task.run(*args)
        except Retry:
            retried = True
        finally:
            task.pop_request()
            if not retried:
                task.after_return("", None, "x", args, {}, None)

    def run(self, until: datetime | None = None) -> None:
        """Everything due by ``until``, or all of it. Stops the test when tasks keep queueing each other."""
        for _ in range(300):
            if not self.queue or (until and self.queue[0][0] > until):
                self.now = max(self.now, until or self.now)
                return
            self.run_next()
        self.case.fail(f"The queue never empties: {self.ran[-6:]}")

    def checks(self, fight: Fight) -> list[str]:
        names = ("link_zkill", "link_old_fights")
        return [f"{when:%d %H:%M}" for when, name, args in self.ran if name in names and args[:1] == (fight.pk,)]


class KillsTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = fleet_owner(permissions=ALL_PERMS)

    def setUp(self):
        cache.clear()
        self.client.force_login(self.user)

    def kills(self, fight: Fight, role: str | None = None) -> set[int]:
        links = fight.fight_killmails.filter(role=role) if role else fight.fight_killmails
        return set(links.values_list("killmail_id", flat=True))

    def lost(self, fight: Fight) -> tuple[int, float]:
        """Losses and ISK as the fight page and the fight list show them."""
        fight.refresh_from_db()
        return sum(fight.summary["losses"].values()), sum(fight.summary["isk_lost"].values())


def reference_fight() -> Fight:
    return max(Fight.objects.all(), key=lambda f: f.engagements.count())


class ReferenceKillsTest(KillsTestCase):
    """The five logs of the reference fight (20:19 to 20:41) and everything zKillboard has of that evening."""

    def upload(self, evening: Evening, *names: str) -> None:
        for name in names:
            evening.upload(name, fixture_bytes(name))

    def core_kills(self) -> set[int]:
        return {
            km["killmail_id"]
            for km in zkill_data()
            if at("20:19") < parse_datetime(km["killmail_time"]) < at("20:46") and km["solar_system_id"] == HOLE
        }

    def test_every_order_of_late_uploads_finds_all_kills(self):
        self.assertEqual(len(self.core_kills()), 21)
        for first in FIVE_LOGS:
            with self.subTest(first=first):
                CombatLog.objects.all().delete()
                Fight.objects.all().delete()
                cache.clear()
                rest = [name for name in FIVE_LOGS if name != first]
                with Evening(self, at("22:30"), zkill_data()).active() as evening:
                    self.upload(evening, first)
                    evening.run(until=at("23:00"))
                    self.upload(evening, *rest[:2])
                    evening.run(until=at("23:30"))
                    self.upload(evening, *rest[2:])
                    evening.run()
                fight = reference_fight()
                self.assertEqual(self.kills(fight, CORE), self.core_kills())
                self.assertEqual(self.lost(fight)[0], 21)

    def test_a_split_shares_the_kills_out(self):
        with Evening(self, at("21:30"), zkill_data()).active() as evening:
            self.upload(evening, *FIVE_LOGS)
            evening.run(until=at("21:35"))
            fight = reference_fight()
            before = dict(fight.fight_killmails.values_list("killmail_id", "role"))
            total = self.lost(fight)
            self.assertGreater(total[0], 15)
            early = {
                km["killmail_id"] for km in zkill_data() if parse_datetime(km["killmail_time"]) < at("20:27")
            } & set(before)
            evening.edit(fight, "split", at="2026-10-25 20:27:00")
            new = Fight.objects.latest("pk")

            def assert_shared_out():
                self.assertEqual(self.kills(fight), early)
                self.assertEqual(self.kills(new), set(before) - early)
                (losses, isk), (new_losses, new_isk) = self.lost(fight), self.lost(new)
                self.assertEqual(losses + new_losses, total[0])
                self.assertAlmostEqual(isk + new_isk, total[1], delta=1)
                self.assertEqual(losses, 4)

            evening.run(until=at("21:35:03"))
            self.assertIsNone(Fight.objects.get(pk=new.pk).zkb_checked_at)
            assert_shared_out()
            # Neither the check of each half nor the later rechecks bring the other half's kills back.
            evening.run()
            self.assertIsNotNone(Fight.objects.get(pk=new.pk).zkb_checked_at)
            assert_shared_out()
            # Pilots known only from the other half's kills are gone with them.
            for half in (fight, new):
                on_kills = set()
                for link in half.fight_killmails.select_related("killmail"):
                    on_kills |= {link.killmail.victim_character_id}
                    on_kills |= {a["character_id"] for a in link.killmail.attackers}
                in_logs = set().union(*half.engagements.values_list("actor_keys", flat=True))
                pilots = half.participants.filter(kind="pilot")
                strangers = pilots.exclude(key__in=in_logs).exclude(character_id__in=on_kills)
                self.assertEqual(set(strangers.values_list("name", flat=True)) - {"Pilot 001"}, set())
            evening.edit(fight, "merge", other=new.pk)
            evening.run(until=evening.now + timedelta(seconds=3))
            merged = reference_fight()
            self.assertEqual(dict(merged.fight_killmails.values_list("killmail_id", "role")), before)
            self.assertEqual(self.lost(merged), total)


ENEMY = "Pilot 002[SH-R](Rifter)"
FRIEND = "Pilot 012[FFEW](Rifter)"


class RecheckTest(KillsTestCase):
    """One small fight at 20:19. Pilot 001's log names Pilot 002, and later logs add more pilots."""

    def setUp(self):
        super().setUp()
        self.killmails = [killmail(1, "20:19:30", 2, 1)]

    def upload(self, evening: Evening, pilot: int, *stretches: tuple[str, str]) -> None:
        evening.upload(
            f"20261025_195145_{90000000 + pilot}.txt",
            combat_log(f"Pilot {pilot:03}", *(stretches or [("20:19:", ENEMY)])),
        )

    def test_a_late_first_upload_gets_the_rechecks_still_ahead(self):
        self.killmails += [killmail(2, "20:19:40", 2, 1), killmail(3, "20:19:50", 2, 1)]
        with Evening(self, at("22:30"), self.killmails).active() as evening:
            evening.posted_after = {2: timedelta(hours=4), 3: timedelta(hours=20)}
            self.upload(evening, 1)
            evening.run()
        fight = Fight.objects.get()
        self.assertEqual(evening.checks(fight), ["25 22:30", "26 02:19", "26 20:19"])
        self.assertEqual(self.kills(fight, CORE), {1, 2, 3})
        self.assertEqual(self.lost(fight), (3, 6.0))

    def test_an_early_upload_still_gets_every_recheck(self):
        with Evening(self, at("20:25"), self.killmails).active() as evening:
            self.upload(evening, 1)
            evening.run()
        self.assertEqual(evening.checks(Fight.objects.get()), ["25 20:25", "25 21:19", "26 02:19", "26 20:19"])

    def test_a_fight_older_than_a_day_is_checked_once(self):
        with Evening(self, at("22:30", day=28), self.killmails).active() as evening:
            self.upload(evening, 1)
            evening.run()
        fight = Fight.objects.get()
        # The kill it links adds nothing to check for, though it does rebuild the fight.
        self.assertEqual(evening.checks(fight), ["28 22:30"])
        self.assertEqual(self.kills(fight), {1})
        self.assertEqual(self.lost(fight)[0], 1)

    def test_a_later_log_is_checked_again(self):
        self.killmails.append(killmail(2, "20:26:30", 12, 6))  # nobody in the first log
        with Evening(self, at("22:30", day=28), self.killmails).active() as evening:
            self.upload(evening, 1)
            evening.run()
            fight = Fight.objects.get()
            self.assertEqual(self.kills(fight), {1})
            self.upload(evening, 6, ("20:19:", ENEMY), ("20:20:", FRIEND))
            evening.run()
            self.assertEqual(self.kills(fight, RELATED), {2})  # 6 minutes after the last hit
            self.upload(evening, 7, ("20:19:", ENEMY), ("20:24:", FRIEND))
            evening.run()
            self.assertEqual(self.kills(fight, CORE), {1, 2})
            self.assertEqual(self.lost(fight)[0], 2)
            # A rebuild for another reason asks nothing.
            checks = evening.checks(fight)
            self.assertEqual(len(checks), 3)
            evening.edit(fight, "side", side="", keys="p:Pilot 002")
            evening.run()
            self.assertEqual(evening.checks(fight), checks)

    def test_a_roam_before_the_fight_does_not_follow_it_in(self):
        """Two of ours made a kill every 12 minutes. The last two are related, and who died there wasn't in the fight."""
        roam = ["19:07", "19:19", "19:31", "19:43", "19:55", "20:07"]
        self.killmails += [killmail(10 + i, f"{clock}:00", 40 + i, 1, 6, 50 + i) for i, clock in enumerate(roam)]
        self.killmails.append(killmail(20, "20:19:40", 2, 1, 6, 60))
        with Evening(self, at("22:30"), self.killmails).active() as evening:
            self.upload(evening, 1)
            self.upload(evening, 6)
            evening.run()
        fight = Fight.objects.get()
        self.assertEqual((self.kills(fight, CORE), self.kills(fight, RELATED)), ({1, 20}, {14, 15}))
        pilots = set(fight.participants.values_list("name", flat=True))
        self.assertEqual(pilots, {"Pilot 001", "Pilot 002", "Pilot 006", "Pilot 060"})
        self.assertEqual(sum(fight.summary["pilots"].values()), 4)
        # The page still says who was lost.
        page = self.client.get(fight.get_absolute_url())
        self.assertEqual(
            [link.victim_name for link in page.context["kills"]], ["Pilot 044", "Pilot 045", "Pilot 002", "Pilot 002"]
        )
        self.assertContains(page, "Pilot 045\n")
        self.assertNotContains(page, "#90000045")
        self.assertEqual([kill["victim"] for kill in kills_for(fight)][:2], ["Pilot 044", "Pilot 045"])

    def test_a_log_that_extends_the_fight_makes_related_kills_count(self):
        self.killmails.append(killmail(2, "20:29:00", 2, 1))
        with Evening(self, at("22:30", day=28), self.killmails).active() as evening:
            self.upload(evening, 1)
            evening.run()
            fight = Fight.objects.get()
            self.assertEqual((self.kills(fight, CORE), self.kills(fight, RELATED)), ({1}, {2}))
            self.upload(evening, 6, ("20:19:", ENEMY), ("20:23:", ENEMY), ("20:27:", ENEMY))
            evening.run()
        self.assertEqual(self.kills(fight, CORE), {1, 2})
        self.assertEqual(self.lost(fight), (2, 3.0))

    def test_a_log_added_during_a_check_gets_a_check_of_its_own(self):
        """Also when the running check finds nothing, so that nothing else rebuilds the fight."""
        self.killmails.append(killmail(2, "20:19:40", 12, 7))
        with Evening(self, at("22:30", day=28), self.killmails).active() as evening:
            self.upload(evening, 1)
            evening.run()
            fight = Fight.objects.get()

            def add_log():
                self.upload(evening, 7, ("20:19:", ENEMY), ("20:20:", FRIEND))
                evening.run(until=evening.now + timedelta(seconds=30))
                self.assertEqual([name for _, name, _ in evening.ran[-2:]], ["process_log", "rebuild_fight"])

            self.upload(evening, 6)
            evening.run_next()  # parses the log
            evening.run_next()  # rebuilds the fight, which queues the check
            evening.on_request = add_log
            evening.run()
            self.assertIsNone(evening.on_request)
            self.assertEqual(self.kills(fight), {1, 2})
            self.assertEqual(self.lost(fight)[0], 2)
            self.assertEqual(len(evening.checks(fight)), 3)

    def test_a_log_whose_rebuild_is_still_due_is_not_covered(self):
        """The check then goes by pilots from before the log came in."""
        self.killmails.append(killmail(2, "20:19:40", 12, 6))
        with Evening(self, at("22:30"), self.killmails).active() as evening:
            self.upload(evening, 1)
            evening.run_next()  # parses the log
            evening.run_next()  # builds the fight
            self.upload(evening, 6, ("20:19:", ENEMY), ("20:20:", FRIEND))
            evening.run_next()
            evening.run_next()
            self.assertEqual([name for _, name, _ in evening.ran[-2:]], ["process_log", "link_zkill"])
            fight = Fight.objects.get()
            self.assertFalse(fight.is_built)
            self.assertEqual(self.kills(fight), {1})
            evening.run(until=at("22:45"))
        self.assertEqual(self.kills(fight), {1, 2})
        self.assertEqual(len(evening.checks(fight)), 2)

    def test_the_next_rebuild_repeats_a_failed_check(self):
        self.killmails.append(killmail(2, "20:19:40", 12, 6))
        with Evening(self, at("22:30", day=28), self.killmails).active() as evening:
            self.upload(evening, 1)
            evening.run()
            fight = Fight.objects.get()
            with mock.patch.object(zkb, "zkb_get", side_effect=requests.ConnectionError("down")):
                self.upload(evening, 6, ("20:19:", ENEMY), ("20:20:", FRIEND))
                with self.assertRaises(requests.ConnectionError):  # after five retries
                    evening.run()
            evening.run()
            self.assertEqual(self.kills(fight), {1})
            evening.edit(fight, "side", side="", keys="p:Pilot 002")
            evening.run()
        self.assertEqual(self.kills(fight), {1, 2})

    def test_a_check_that_gives_up_leaves_the_later_ones(self):
        """Whatever ends it: zKillboard being down or limiting us, too many other checks, or an odd killmail."""
        soon = at("20:25").timestamp() + 7200
        for error in (requests.ConnectionError("down"), zkb.ZkbRateLimited(soon), LockBusy("zkb"), KeyError("odd")):
            with self.subTest(error=error), Evening(self, at("20:25"), self.killmails).active() as evening:
                Fight.objects.all().delete()
                CombatLog.objects.all().delete()
                self.upload(evening, 1)
                with mock.patch.object(zkb, "zkb_get", side_effect=error), self.assertRaises(type(error)):
                    evening.run()
                fight = Fight.objects.get()
                tries = 1 if isinstance(error, KeyError) else 6
                self.assertEqual(len(evening.checks(fight)), tries)
                self.assertEqual(len(evening.queue), 1)
                evening.run()
                later = ["25 21:19", "26 02:19", "26 20:19"]
                if isinstance(error, zkb.ZkbRateLimited):
                    later = later[1:]  # it ended after the first one was due
                self.assertEqual(evening.checks(fight)[tries:], later)
                self.assertEqual(self.kills(fight), {1})

    def test_an_old_fight_gets_the_kills_among_pilots_only_seen_on_other_kills(self):
        self.killmails += [killmail(2, "20:19:40", 2, 1, 50), killmail(3, "20:19:50", 51, 50)]
        with Evening(self, at("22:30", day=28), self.killmails).active() as evening:
            self.upload(evening, 1)
            evening.run()
        fight = Fight.objects.get()
        self.assertEqual(len(evening.checks(fight)), 1)
        self.assertEqual(self.kills(fight, CORE), {1, 2, 3})

    def test_a_kill_posted_after_a_split_goes_to_one_half(self):
        self.killmails.append(killmail(2, "20:27:30", 2, 1))  # core for the second half only
        with Evening(self, at("22:30"), self.killmails).active() as evening:
            evening.posted_after = {2: timedelta(hours=20)}  # the first half's last check comes first
            self.upload(evening, 1, ("20:19:", ENEMY), ("20:23:", ENEMY))
            evening.run(until=at("22:40"))
            fight = Fight.objects.get()
            evening.edit(fight, "split", at="2026-10-25 20:21:00")
            evening.run()
        new = Fight.objects.latest("pk")
        self.assertEqual((self.kills(fight), self.kills(new)), ({1}, {2}))
        self.assertEqual((self.lost(fight)[0], self.lost(new)[0]), (1, 1))

    def test_a_check_waits_for_another_one_of_the_same_fight(self):
        with Evening(self, at("22:30"), self.killmails).active() as evening:
            self.upload(evening, 1)

            def recheck():
                tasks.link_zkill.apply_async(args=[Fight.objects.get().pk, 1])
                evening.run_next()

            evening.on_request = recheck
            evening.run(until=at("22:35"))
            fight = Fight.objects.get()
            self.assertEqual(evening.checks(fight), ["25 22:30", "25 22:30", "25 22:31"])
            # The one that waited has nothing to add, so it asks nothing. An hour later it would.
            with mock.patch.object(zkb, "link_fight", return_value=0) as link:
                tasks.link_zkill.run(fight.pk, 1)
                link.assert_not_called()
                evening.now += timedelta(hours=1)
                tasks.link_zkill.run(fight.pk, 1)
                link.assert_called_once()

    def test_a_fight_checked_before_coverage_was_recorded_is_checked_once_more(self):
        with Evening(self, at("22:30", day=28), self.killmails).active() as evening:
            self.upload(evening, 1)
            evening.run()
            Fight.objects.update(zkb_coverage="")
            fight = Fight.objects.get()
            for _ in range(2):
                bump_versions([fight.pk])
                tasks.rebuild_fight.apply_async(args=[fight.pk])
                evening.run()
        self.assertEqual(len(evening.checks(fight)), 2)

    def test_when_the_next_check_starts(self):
        """Soon, except for uploads that come one by one after a fight, which share a check. Fights that ended over a
        day ago take turns, behind all other tasks. An upgrade leaves many of those to check."""
        with Evening(self, at("22:30", day=28), self.killmails).active() as evening:
            self.upload(evening, 1)
            evening.run()
            fight = Fight.objects.get()
            one_fight = {"args": [fight.pk, 0], "priority": 6}
            for now, checked_at, task, options in (
                (at("22:30", day=28), None, tasks.link_old_fights, {"priority": 8}),
                (at("22:30", day=28), at("22:25", day=28), tasks.link_zkill, {**one_fight, "countdown": 300}),
                (at("22:30", day=28), at("21:30", day=28), tasks.link_old_fights, {"priority": 8}),
                (at("22:30"), None, tasks.link_zkill, {**one_fight, "countdown": 5}),
                (at("22:30"), at("21:30"), tasks.link_zkill, {**one_fight, "countdown": 5}),
            ):
                evening.now = now
                Fight.objects.update(zkb_coverage="", zkb_checked_at=checked_at)
                bump_versions([fight.pk])
                with mock.patch.object(task, "apply_async") as queue:
                    tasks.rebuild_fight.run(fight.pk)
                queue.assert_called_once_with(**options)
                self.assertFalse(evening.queue)

    def test_restoring_a_fight_checks_it_again(self):
        with Evening(self, at("22:30", day=28), self.killmails).active() as evening:
            self.upload(evening, 1)
            evening.run()
            fight = Fight.objects.get()
            deletion.delete_fight(fight, self.user)
            self.upload(evening, 6)
            evening.run()
            self.assertIsNone(Fight.objects.exclude(pk=fight.pk).first())
            self.killmails.append(killmail(2, "20:19:40", 2, 6))
            deletion.restore_fight(fight, self.user)
            evening.run()
        self.assertEqual(self.kills(fight), {1, 2})

    def test_coverage_follows_the_logs_and_not_the_pilots(self):
        with Evening(self, at("22:30", day=28), self.killmails).active() as evening:
            self.upload(evening, 1)
            self.upload(evening, 6)
            evening.run()
            fight = Fight.objects.get()
            before = zkb.coverage(fight)
            self.assertTrue(zkb.is_covered(fight))
            fight.participants.all().delete()
            self.assertEqual(zkb.coverage(fight), before)
            # Parsing the log again replaces its engagements, but it covers what it did before.
            tasks.process_log.apply_async(args=[CombatLog.objects.latest("pk").pk])
            evening.run()
            self.assertEqual(zkb.coverage(fight), before)
            engagement = fight.engagements.first()
            engagement.end_at += timedelta(seconds=1)
            engagement.save()
            self.assertNotEqual(zkb.coverage(fight), before)
            self.assertFalse(zkb.is_covered(fight))


class OldFightsTest(KillsTestCase):
    """Fights that ended over a day ago take turns at zKillboard, so that their checks never take all worker threads."""

    def upload(self, evening: Evening, *minutes: str) -> list[Fight]:
        """One log with a fight at each of ``minutes``, which are given in order."""
        stretches = [(f"{minute}:", ENEMY) for minute in minutes]
        evening.upload("20261025_195145_90000001.txt", combat_log("Pilot 001", *stretches))
        evening.run()
        fights = list(Fight.objects.order_by("start_at"))
        self.assertEqual(len(fights), len(minutes))
        return fights

    def upgrade(self, evening: Evening) -> None:
        """What fightlog_reparse leaves in the queue: 0.2.0 didn't record which logs a check went by."""
        evening.now += timedelta(hours=1)
        evening.ran.clear()
        Fight.objects.update(zkb_coverage="")
        fight_ids = list(Fight.objects.order_by("pk").values_list("pk", flat=True))
        bump_versions(fight_ids)
        for fight_id in fight_ids:
            tasks.rebuild_fight.apply_async(args=[fight_id])

    def order(self, evening: Evening) -> list[int]:
        return [args[0] for _, name, args in evening.ran if name == "link_old_fights" and args]

    def test_after_an_upgrade_only_one_check_is_queued_at_a_time(self):
        with Evening(self, at("22:30", day=28), []).active() as evening:
            fights = self.upload(evening, "20:00", "20:20", "20:40", "21:00")
            self.upgrade(evening)
            while evening.queue:
                evening.run_next()
                checks = [task.name for _, _, task, _, _ in evening.queue if "rebuild" not in task.name]
                self.assertLessEqual(len(checks), 1)
        self.assertEqual(self.order(evening), [fight.pk for fight in reversed(fights)])  # the latest first
        self.assertNotIn("link_zkill", [name for _, name, _ in evening.ran])
        self.assertTrue(all(zkb.is_covered(fight) for fight in fights))

    def test_a_run_checks_one_fight_and_lets_other_tasks_go_first(self):
        with Evening(self, at("22:30", day=28), []).active() as evening:
            self.upload(evening, "20:00", "20:20")
            Fight.objects.update(zkb_coverage="")
            evening.now += timedelta(hours=1)
            for left in (1, 0):
                with mock.patch.object(tasks.link_old_fights, "apply_async") as queue:
                    tasks.link_old_fights.run()
                queue.assert_called_once_with(countdown=None, priority=8)
                self.assertEqual(Fight.objects.filter(zkb_coverage="").count(), left)
            with mock.patch.object(tasks.link_old_fights, "apply_async") as queue:
                tasks.link_old_fights.run()
            queue.assert_not_called()

    def test_a_new_upload_does_not_wait_for_all_the_others(self):
        with Evening(self, at("22:30", day=28), []).active() as evening:
            new, *others = self.upload(evening, "20:00", "20:20", "20:40")
            self.upgrade(evening)
            Fight.objects.filter(pk=new.pk).update(zkb_checked_at=None)
            evening.run()
        self.assertEqual(self.order(evening), [new.pk, *(fight.pk for fight in reversed(others))])

    def test_a_fight_whose_check_fails_holds_up_no_other(self):
        for error, minutes in ((requests.ConnectionError("down"), 5), (KeyError("odd killmail"), 0)):
            with self.subTest(error=error), Evening(self, at("22:30", day=28), []).active() as evening:
                Fight.objects.all().delete()
                CombatLog.objects.all().delete()
                first, second, bad = self.upload(evening, "20:00", "20:20", "20:40")
                check = zkb.link_fight

                def fail_one(fight, check=check, bad=bad, error=error):
                    changed = check(fight)
                    if fight.pk == bad.pk:
                        Fight.objects.filter(pk=fight.pk).update(zkb_coverage="", zkb_checked_at=at("20:00", day=27))
                        raise error
                    return changed

                self.upgrade(evening)
                started = evening.now
                with mock.patch.object(zkb, "link_fight", fail_one):
                    evening.run()
                    self.assertEqual(self.order(evening), [bad.pk, second.pk, first.pk] + [bad.pk] * 4)
                    self.assertEqual(evening.now - started, timedelta(minutes=5 * minutes))
                # The daily task has another go.
                evening.ran.clear()
                tasks.purge_expired_logs.run()
                evening.run()
                self.assertEqual(self.order(evening), [])
                cache.delete(f"fightlog-zkb-failures-{bad.pk}")  # it lasts a day
                tasks.purge_expired_logs.run()
                evening.run()
                self.assertEqual(self.order(evening), [bad.pk])
                self.assertTrue(zkb.is_covered(bad))

    def test_the_next_run_waits_when_zkillboard_is_not_available(self):
        with Evening(self, at("22:30", day=28), []).active() as evening:
            (fight,) = self.upload(evening, "20:00")
            Fight.objects.update(zkb_coverage="")
            evening.now += timedelta(hours=1)
            for error, countdown in (
                (zkb.ZkbRateLimited(evening.now.timestamp() + 20), 21),
                (LockBusy("zkb"), 60),
            ):
                with (
                    mock.patch.object(zkb, "link_fight", side_effect=error),
                    mock.patch.object(tasks.link_old_fights, "apply_async") as queue,
                ):
                    tasks.link_old_fights.run()
                queue.assert_called_once_with(countdown=countdown, priority=8)
            self.assertEqual(zkb.next_old_fight(evening.now, evening.now), fight)  # no failure of this fight

    def test_restoring_many_fights_queues_one_check_at_a_time(self):
        with Evening(self, at("22:30", day=28), []).active() as evening:
            fights = self.upload(evening, "20:00", "20:20", "20:40")
            evening.now += timedelta(hours=1)
            evening.ran.clear()
            ids = [fight.pk for fight in fights]
            for action in ("delete", "restore"):
                self.client.post(reverse("fightlog:bulk"), {"action": action, "fights": ids})
            self.assertFalse(Fight.objects.exclude(deleted_at=None).exists())
            self.assertEqual([task.name for _, _, task, _, _ in evening.queue], ["fightlog.tasks.link_old_fights"])
            evening.run()
        self.assertEqual(self.order(evening), ids[::-1])

    def test_a_run_stays_in_the_queue_until_it_has_asked_for_the_next(self):
        """Otherwise all checks end with a worker that is stopped in the middle of one."""
        self.assertTrue(tasks.link_old_fights.acks_late)

    def test_two_runs_never_check_at_the_same_time(self):
        with Evening(self, at("22:30", day=28), []).active() as evening:
            self.upload(evening, "20:00")
            Fight.objects.update(zkb_coverage="")
            evening.now += timedelta(hours=1)
            with cache_lock("zkb-old-fights"), mock.patch.object(zkb, "link_fight") as check:
                for _ in range(3):  # however many ask, one is left waiting
                    tasks.link_old_fights.run()
                check.assert_not_called()
            self.assertEqual([due - evening.now for due, *_ in evening.queue], [timedelta(seconds=10)])

    def test_which_fights_are_left_out(self):
        with Evening(self, at("22:30", day=28), []).active() as evening:
            (fight,) = self.upload(evening, "20:00")
            now = evening.now + timedelta(hours=1)
            day_ago, just_now = now - timedelta(days=1), now - timedelta(minutes=10)
            self.assertIsNone(zkb.next_old_fight(day_ago, just_now))  # checked
            Fight.objects.update(zkb_coverage="")
            self.assertEqual(zkb.next_old_fight(day_ago, just_now), fight)
            for left_out in (
                {"deleted_at": now},
                {"end_at": now - timedelta(hours=23)},
                {"data_version": fight.data_version + 1},  # its rebuild asks again
                {"zkb_checked_at": now - timedelta(minutes=5)},
            ):
                with self.subTest(left_out=left_out):
                    before = {name: getattr(fight, name) for name in left_out}
                    Fight.objects.update(**left_out)
                    self.assertIsNone(zkb.next_old_fight(day_ago, just_now))
                    Fight.objects.update(**before)
            with mock.patch.object(app_settings, "FIGHTLOG_ZKB_ENABLED", False):
                evening.now = now
                tasks.link_old_fights.run()
            self.assertFalse(evening.queue)


class KillOwnerTest(KillsTestCase):
    """Fights at made-up times, with kills linked by hand: whose is each after the next rebuild?"""

    def log(self, pilot: int, *minutes: str) -> CombatLog:
        """The log of a pilot who shoots for 8 seconds from each of ``minutes`` on."""
        data = combat_log(f"Pilot {pilot:03}", *[(f"{minute}:", ENEMY) for minute in minutes])
        with offline(), self.captureOnCommitCallbacks(execute=False):
            log = ingest.accept_upload(self.user, f"20261025_195145_{90000000 + pilot}.txt", data).log
            ingest.process_log(log)
        return log

    def link(self, fight: Fight, **roles: str) -> dict[str, int]:
        """Link a kill at each time, given as t2019 or t201930, with its role."""
        ids = {}
        for number, (name, role) in enumerate(roles.items(), start=1):
            digits = name[1:].ljust(6, "0")
            clock = f"{digits[:2]}:{digits[2:4]}:{digits[4:]}"
            ids[name] = zkb.save_killmail(killmail(number, clock, 2, 1)).pk
            FightKillmail.objects.create(fight=fight, killmail_id=ids[name], role=role)
        return ids

    def rebuild(self, *fights: Fight) -> None:
        for fight in fights:
            bump_versions([fight.pk])
            with offline():
                rebuild_fight(fight.pk)
            fight.refresh_from_db()

    def times(self, fight: Fight, role: str | None = None) -> list[str]:
        links = fight.fight_killmails.filter(role=role) if role else fight.fight_killmails
        return [f"{t:%H:%M:%S}" for t in links.order_by("killmail__time").values_list("killmail__time", flat=True)]

    def split(self, fight: Fight, clock: str) -> Fight:
        with self.captureOnCommitCallbacks(execute=False):
            return curation.split_fight(fight, at(clock), self.user)

    def one_fight(self, *minutes: str) -> Fight:
        self.log(1, *minutes)
        fight = Fight.objects.order_by("pk").first()
        for other in Fight.objects.exclude(pk=fight.pk):
            with self.captureOnCommitCallbacks(execute=False):
                fight = curation.merge_fights([fight, other], self.user)
        return fight

    def test_halves_share_out_the_kills_around_them(self):
        fight = self.one_fight("20:10", "20:14", "20:18")
        self.link(
            fight,
            t2000=RELATED,  # nearer to the first half
            t200900=CORE,
            t201402=CORE,
            t201500=CORE,  # between the halves, one minute after the first
            t201730=CORE,  # between them, half a minute before the second
            t201804=CORE,
            t202200=CORE,
            t2030=RELATED,
        )
        new = self.split(fight, "20:17")
        self.assertEqual(self.kills(new), self.kills(fight))
        early, late = ["20:00:00", "20:09:00", "20:14:02", "20:15:00"], ["20:17:30", "20:18:04", "20:22:00", "20:30:00"]
        for order in ([fight, new], [new, fight], [fight, new]):
            self.rebuild(*order)
            self.assertEqual((self.times(fight), self.times(new)), (early, late))
        self.assertEqual((self.lost(fight)[0], self.lost(new)[0]), (3, 3))
        with self.captureOnCommitCallbacks(execute=False):
            merged = curation.merge_fights([fight, new], self.user)
        self.rebuild(merged)
        self.assertEqual(self.times(merged), early + late)
        self.assertEqual(self.lost(merged)[0], 6)

    def test_a_long_break_is_not_part_of_the_fight(self):
        """Fights hours apart were merged. What the same pilots did in between isn't in any log of this fight."""
        fight = self.one_fight("17:10", "20:10")
        self.link(
            fight,
            t1712=CORE,
            t1720=RELATED,  # shortly after the first stretch
            t1830=CORE,
            t1900=RELATED,
            t2005=CORE,  # shortly before the second one
            t201004=CORE,
        )
        self.rebuild(fight)
        self.assertEqual(self.times(fight, CORE), ["17:12:00", "20:10:04"])
        self.assertEqual(self.times(fight, RELATED), ["17:20:00", "20:05:00"])
        # A new check goes by the same rule.
        times = ("17:12", "17:20", "18:30", "19:00", "20:05", "20:10:04")
        everything = [killmail(number, clock, 2, 1) for number, clock in enumerate(times, start=1)]
        fight.fight_killmails.all().delete()
        with offline(), mock.patch.object(zkb, "zkb_get", lambda path: everything):
            zkb.link_fight(fight, now=at("22:30"))
        self.assertEqual(self.times(fight, CORE), ["17:12:00", "20:10:04"])
        self.assertEqual(self.times(fight, RELATED), ["17:20:00", "20:05:00"])

    def test_a_long_break_after_a_stretch_shorter_than_the_clock_offset(self):
        """The fight's start is then after its first stretch, and its end before the last one."""
        fight = self.one_fight("17:10", "20:10")
        self.rebuild(fight)
        Fight.objects.filter(pk=fight.pk).update(start_at=at("17:10:09"), end_at=at("20:09:59"))
        fight.refresh_from_db()
        everything = [
            killmail(1, "17:10:03", 2, 1),
            killmail(2, "20:10:04", 2, 1),
            *[killmail(n, f"18:3{n}", 2, 1, system=OTHER_HOLE) for n in range(3, 7)],
        ]
        with offline(), mock.patch.object(zkb, "zkb_get", lambda path: everything):
            zkb.link_fight(fight, now=at("22:30"))
        self.assertEqual(self.times(fight, CORE), ["17:10:03", "20:10:04"])
        fight.refresh_from_db()
        self.assertEqual(fight.system_id, HOLE)

    def test_a_short_break_is_part_of_the_fight(self):
        fight = self.one_fight("20:10", "20:35")
        self.link(fight, t2022=CORE)
        self.rebuild(fight)
        self.assertEqual(self.times(fight, CORE), ["20:22:00"])

    def test_a_setting_that_joins_logs_further_apart(self):
        with mock.patch.object(app_settings, "FIGHTLOG_MERGE_TOLERANCE_SECONDS", 3600):
            self.log(1, "17:10")
            self.log(6, "17:50")
            fight = Fight.objects.get()
            self.link(fight, t1730=CORE)
            self.rebuild(fight)
            self.assertEqual(self.times(fight, CORE), ["17:30:00"])

    def test_halves_without_a_common_log_share_no_kill(self):
        self.log(1, "20:10")
        self.log(6, "20:11", "20:14")
        fight = Fight.objects.get()
        Engagement.objects.filter(log__listener_name="Pilot 006").update(start_at=at("20:11"))
        self.link(fight, t201004=CORE, t201103=CORE)
        new = self.split(fight, "20:11")
        self.assertFalse(set(fight.engagements.values_list("log")) & set(new.engagements.values_list("log")))
        self.rebuild(fight, new)
        self.assertEqual((self.times(fight), self.times(new)), (["20:10:04"], ["20:11:03"]))

    def test_a_fight_split_twice_shares_out_its_kills_too(self):
        fight = self.one_fight("20:10", "20:14", "20:18")
        self.link(fight, t200900=CORE, t201003=CORE, t201403=CORE, t201803=CORE, t202000=CORE)
        last = self.split(fight, "20:17")
        middle = self.split(fight, "20:13")
        self.rebuild(middle, last, fight)
        self.assertEqual(self.times(fight), ["20:09:00", "20:10:03"])
        self.assertEqual(self.times(middle), ["20:14:03"])
        self.assertEqual(self.times(last), ["20:18:03", "20:20:00"])

    def test_a_half_that_was_merged_away_counts_as_the_fight_it_is_in_now(self):
        fight = self.one_fight("20:10", "20:14", "20:18")
        self.link(fight, t201500=CORE, t201700=CORE)
        middle = self.split(fight, "20:13")
        last = self.split(middle, "20:17")
        with self.captureOnCommitCallbacks(execute=False):
            merged = curation.merge_fights([fight, middle], self.user)
        self.assertEqual(merged.pk, fight.pk)
        self.rebuild(last, merged)
        self.assertEqual((self.times(merged), self.times(last)), (["20:15:00"], ["20:17:00"]))

    def test_a_deleted_half_keeps_its_kills(self):
        fight = self.one_fight("20:10", "20:14")
        self.link(fight, t201003=CORE, t201300=CORE, t201403=CORE, t201500=CORE)
        new = self.split(fight, "20:13")
        deletion.delete_fight(new, self.user)
        self.rebuild(fight, new)
        everything = [killmail(n, clock, 2, 1) for n, clock in enumerate(["20:10:03", "20:13", "20:14:03", "20:15"], 1)]
        with offline(), mock.patch.object(zkb, "zkb_get", lambda path: everything):
            self.assertEqual(zkb.link_fight(fight, now=at("22:30")), 0)
        self.assertEqual(self.times(fight), ["20:10:03"])
        self.assertEqual(self.times(new), ["20:13:00", "20:14:03", "20:15:00"])

    def test_a_split_made_before_kills_were_shared_out_is_corrected(self):
        fight = self.one_fight("20:10", "20:14")
        ids = self.link(fight, t201003=CORE, t201300=CORE, t201403=CORE, t201500=CORE)
        new = self.split(fight, "20:12")
        # As a check of its own used to find them, while the first half kept them all.
        new.fight_killmails.exclude(killmail_id=ids["t201403"]).delete()
        self.rebuild(fight)
        # The second half's check never found the other two, so they stay where they are.
        self.assertEqual(self.times(fight), ["20:10:03", "20:13:00", "20:15:00"])

    def test_an_empty_half_gets_no_kills(self):
        fight = self.one_fight("20:10")
        self.link(fight, t201003=CORE)
        self.assertIsNone(self.split(fight, "20:30"))  # nothing to split off
        self.assertEqual(self.times(fight), ["20:10:03"])
        moved = self.split(fight, "20:05")
        self.assertEqual((self.times(fight), self.times(moved)), ([], ["20:10:03"]))
        self.rebuild(fight, moved)
        self.assertEqual((self.times(fight), self.times(moved)), ([], ["20:10:03"]))

    def test_kills_at_the_edge_survive_a_shift_of_the_clock_offsets(self):
        fight = self.one_fight("20:10")
        start, end = fight.start_at, fight.end_at
        first, last = start - zkb.CORE_BEFORE, end + zkb.CORE_AFTER
        for shift in (-2, 2):
            # The check went by start and end as the rebuild before it had them.
            moved = timedelta(seconds=shift)
            fight.fight_killmails.all().delete()
            self.link(fight, **{f"t{first + moved:%H%M%S}": CORE, f"t{last + moved:%H%M%S}": CORE})
            self.rebuild(fight)
            self.assertEqual(len(self.times(fight, CORE)), 2)

    def test_halves_agree_although_clock_offsets_move_their_start_and_end(self):
        fight = self.one_fight("20:10")
        self.link(fight, t201002=CORE, t201003=CORE, t201004=CORE, t201005=CORE)
        new = self.split(fight, "20:10:04")
        for shift in (2, -2):
            moved = timedelta(seconds=shift)
            Fight.objects.filter(pk=fight.pk).update(end_at=at("20:10:03") + moved)
            Fight.objects.filter(pk=new.pk).update(start_at=at("20:10:04") - moved)
            self.rebuild(fight, new)
            self.assertEqual(self.times(fight), ["20:10:02", "20:10:03"])
            self.assertEqual(self.times(new), ["20:10:04", "20:10:05"])

    def test_two_fights_of_one_evening_leave_each_other_their_kills(self):
        self.log(1, "20:10", "20:30")
        self.log(6, "20:20")
        first, other_log, third = Fight.objects.order_by("start_at")
        self.assertEqual(other_log.engagements.get().log.listener_name, "Pilot 006")
        ids = self.link(first, t201003=CORE, t201400=CORE, t202003=RELATED, t202400=RELATED, t203003=RELATED)
        FightKillmail.objects.create(fight=third, killmail_id=ids["t203003"], role=CORE)
        self.rebuild(first, third)
        # A fight that has none of its logs takes nothing from it, even one with the same enemy.
        self.assertEqual(self.times(first), ["20:10:03", "20:14:00", "20:20:03", "20:24:00"])
        self.assertEqual(self.times(third), ["20:30:03"])

    def test_a_kill_that_counts_in_no_other_fight_stays(self):
        """Although it is right after this fight and in the middle of another one from the same log."""
        self.log(1, "20:10", "20:30")
        self.log(6, "20:20", "20:24", "20:28", "20:32")
        first, longer = Fight.objects.order_by("start_at")
        Engagement.objects.filter(fight=longer, log__listener_name="Pilot 001").update(start_at=at("20:12"))
        ids = self.link(first, t201300=CORE, t201400=CORE, t201430=CORE)
        # In the other fight's hole nobody died at 20:14: its check calls the kill related.
        FightKillmail.objects.create(fight=longer, killmail_id=ids["t201400"], role=RELATED)
        FightKillmail.objects.create(fight=longer, killmail_id=ids["t201430"], role=CORE)
        self.rebuild(first, longer)
        self.assertEqual(self.times(first), ["20:13:00", "20:14:00"])
        self.assertEqual(self.lost(first)[0], 2)

    def test_a_merge_around_a_fight_leaves_it_its_kills(self):
        """Also those outside its own logs, which are during no log of the merged fight either."""
        other = "Pilot 008[YAGAS](Rifter)"
        kills = [killmail(1, "20:00:05", 2, 1), killmail(2, "20:30:05", 8, 1), killmail(3, "20:31:00", 8, 1)]
        with Evening(self, at("22:30", day=28), kills + [killmail(4, "21:00:05", 2, 1)]).active() as evening:
            stretches = [("20:00:", ENEMY), ("20:30:", other), ("21:00:", ENEMY)]
            evening.upload("20261025_195145_90000001.txt", combat_log("Pilot 001", *stretches))
            evening.run()
            first, middle, last = Fight.objects.order_by("start_at")
            evening.edit(first, "merge", other=last.pk)
            evening.run()
        self.assertEqual((self.kills(first), self.kills(middle)), ({1, 4}, {2, 3}))
        self.assertEqual((self.lost(first), self.lost(middle)), ((2, 5.0), (2, 5.0)))

    def test_a_half_keeps_a_kill_in_its_window_that_is_nearer_to_the_other_one(self):
        """The other half would only have it as related."""
        fight = self.one_fight("20:10", "20:17")
        self.link(fight, t201420=CORE)
        new = self.split(fight, "20:15")
        self.rebuild(fight, new)
        self.assertEqual((self.times(fight, CORE), self.times(new)), (["20:14:20"], []))

    def test_a_side_fight_in_the_same_hole_keeps_the_kills_that_end_it(self):
        """The battle, which others log until later, has them too: its pilot 001 died there, in the same system."""
        yagas = "Pilot 008[YAGAS](Rifter)"
        kills = [killmail(1, "20:04:00", 2, 1, 6), killmail(2, "20:17:30", 8, 1), killmail(3, "20:18:20", 1, 8, 50)]
        battle, brawl = [(f"20:{m:02}:", ENEMY) for m in range(0, 30)], [(f"20:{m}:", yagas) for m in (15, 16, 17)]
        with Evening(self, at("22:30"), kills).active() as evening:
            evening.upload("20261025_195145_90000001.txt", combat_log("Pilot 001", *battle[:6], *brawl))
            evening.run(until=at("22:40"))
            evening.upload("20261025_195145_90000006.txt", combat_log("Pilot 006", *battle))
            evening.run()
        long, side = Fight.objects.order_by("start_at")
        self.assertEqual((self.kills(long), self.kills(side)), ({1}, {2, 3}))

    def test_a_late_log_of_the_whole_fight_leaves_each_kill_in_one_half(self):
        kills = [killmail(1, "20:02:30", 2, 1, 6), killmail(2, "20:12:30", 2, 1, 6), killmail(3, "20:16:30", 2, 1, 6)]
        stretches = [(f"20:{m:02}:", ENEMY) for m in range(0, 17)]
        with Evening(self, at("22:30"), kills).active() as evening:
            evening.upload("20261025_195145_90000001.txt", combat_log("Pilot 001", *stretches))
            evening.run(until=at("22:40"))
            fight = Fight.objects.get()
            evening.edit(fight, "split", at="2026-10-25 20:08:00")
            evening.run(until=at("22:50"))
            new = Fight.objects.latest("pk")
            self.assertEqual((self.kills(fight), self.kills(new)), ({1}, {2, 3}))
            evening.upload("20261025_195145_90000006.txt", combat_log("Pilot 006", *stretches))
            evening.run()
        self.assertEqual(len(self.kills(fight)) + len(self.kills(new)), 3)
        self.assertIn(2, self.kills(new))

    def test_a_split_at_a_jump_loses_no_kill(self):
        """The last ship in the first hole dies when the second half's first shots are nearer."""
        other = "Pilot 008[YAGAS](Rifter)"
        kills = [killmail(1, "20:03:00", 2, 1, 6), killmail(2, "20:08:00", 2, 1, 6)]
        kills += [killmail(n, f"20:{n}:00", 8, 1, 6, system=OTHER_HOLE) for n in (11, 12)]
        stretches = [(f"20:{m:02}:", ENEMY) for m in range(0, 7)] + [(f"20:{m:02}:", other) for m in range(9, 15)]
        for day in (25, 28):
            with self.subTest(day=day), Evening(self, at("22:30", day=day), kills).active() as evening:
                Fight.objects.all().delete()
                CombatLog.objects.all().delete()
                cache.clear()
                evening.upload("20261025_195145_90000001.txt", combat_log("Pilot 001", *stretches))
                evening.run(until=evening.now + timedelta(hours=1))
                fight = Fight.objects.get()
                evening.edit(fight, "split", at="2026-10-25 20:09:00")
                evening.run()
                new = Fight.objects.latest("pk")
                self.assertEqual((self.kills(fight, CORE), self.kills(new, CORE)), ({1, 2}, {11, 12}))

    def test_a_kill_given_back_during_a_check_is_asked_for_again(self):
        """Two workers check the halves at once. The second lets go of the kill when the first has just decided."""
        other = "Pilot 008[YAGAS](Rifter)"
        kills = [killmail(1, "20:03:00", 2, 1, 6), killmail(2, "20:08:00", 2, 1, 6)]
        kills += [killmail(n, f"20:{n}:00", 8, 1, 6, system=OTHER_HOLE) for n in (11, 12)]
        stretches = [(f"20:{m:02}:", ENEMY) for m in range(0, 7)] + [(f"20:{m:02}:", other) for m in range(9, 15)]
        with Evening(self, at("22:30", day=28), kills).active() as evening:
            evening.upload("20261025_195145_90000001.txt", combat_log("Pilot 001", *stretches))
            evening.run(until=evening.now + timedelta(hours=1))
            fight = Fight.objects.get()
            evening.edit(fight, "split", at="2026-10-25 20:09:00")
            new = Fight.objects.latest("pk")

            def zkb_get(path):
                running = evening.ran[-1][1:]
                if path.startswith("solarSystemID") and running == ("link_zkill", (fight.pk, 0)):
                    while not evening.checks(new) and evening.queue:
                        evening.run_next()
                return evening.zkb_get(path)

            with mock.patch.object(zkb, "zkb_get", zkb_get):
                evening.run()
        self.assertEqual((self.kills(fight, CORE), self.kills(new, CORE)), ({1, 2}, {11, 12}))

    def test_a_fight_gets_a_kill_back_when_the_closer_fight_loses_its_log(self):
        other = "Pilot 008[YAGAS](Rifter)"
        kills = [killmail(1, "20:03:00", 2, 1), killmail(2, "20:08:20", 2, 1), killmail(3, "20:14:00", 2, 1, 6)]
        early, late = [(f"20:{m:02}:", ENEMY) for m in range(0, 6)], [(f"20:{m}:", ENEMY) for m in range(11, 17)]
        with Evening(self, at("22:30", day=28), kills).active() as evening:
            evening.upload("20261025_195145_90000001.txt", combat_log("Pilot 001", *early, *late))
            evening.upload(
                "20261025_195145_90000006.txt", combat_log("Pilot 006", ("20:09:", other), ("20:10:", ENEMY), *late)
            )
            evening.run()
            first, second = Fight.objects.order_by("start_at")
            self.assertEqual((self.kills(first, CORE), self.kills(second, CORE)), ({1}, {2, 3}))
            with self.captureOnCommitCallbacks(execute=False):
                curation.delete_log(CombatLog.objects.get(listener_name="Pilot 006"), self.user)
            evening.run()
        self.assertEqual((self.kills(first, CORE), self.kills(second, CORE)), ({1, 2}, {3}))

    def test_related_kills_stay_as_far_out_as_a_check_takes_them(self):
        fight = self.one_fight("20:10")
        chain = {"t194000": RELATED, "t195400": RELATED, "t202900": RELATED, "t204300": RELATED}
        self.link(fight, t192000=CORE, t201003=CORE, t211000=RELATED, **chain)
        self.rebuild(fight)
        # Nothing else happened within 15 minutes of 19:20, which a longer fight covered, or of 21:10.
        self.assertEqual(self.times(fight, RELATED), ["19:40:00", "19:54:00", "20:29:00", "20:43:00"])
        self.assertEqual(self.times(fight, CORE), ["20:10:03"])

    def test_a_fight_that_lost_a_log_loses_the_kills_only_that_one_covered(self):
        self.log(1, "20:10")
        longer = self.log(6, "20:10", "20:14", "20:18", "20:22", "20:26", "20:30", "20:34", "20:38")
        fight = Fight.objects.get()
        self.link(fight, t201003=CORE, t201400=CORE, t202000=CORE, t203803=CORE)
        with self.captureOnCommitCallbacks(execute=False):
            curation.delete_log(longer, self.user)
        with offline():
            rebuild_fight(fight.pk)
        self.assertEqual(
            (self.times(fight, CORE), self.times(fight, RELATED)), (["20:10:03", "20:14:00"], ["20:20:00"])
        )
        self.assertEqual(self.lost(fight)[0], 2)

    def test_whatever_a_check_links_the_next_rebuild_keeps(self):
        """Kills every four minutes, two hours around the fight, in two systems, and in every order."""
        fight = self.one_fight("20:10", "20:14", "20:18")
        new = self.split(fight, "20:16")
        self.rebuild(fight, new)
        clocks = [f"{19 + m // 60}:{m % 60:02}:{(m * 7) % 60:02}" for m in range(15, 135, 4)]
        kms = [killmail(n, clock, 2, 1, system=HOLE if n % 5 else OTHER_HOLE) for n, clock in enumerate(clocks, 1)]
        for ordered in (kms, kms[::-1], kms[1::2] + kms[::2]):
            new.fight_killmails.all().delete()
            for half in (fight, new, fight):
                half.fight_killmails.all().delete()
                with offline(), mock.patch.object(zkb, "zkb_get", lambda path, rows=ordered: rows):
                    zkb.link_fight(half, now=at("22:30"))
                linked = dict(half.fight_killmails.values_list("killmail_id", "role"))
                self.assertGreater(Counter(linked.values())[RELATED], 1)
                self.rebuild(half)
                self.assertEqual(dict(half.fight_killmails.values_list("killmail_id", "role")), linked)
            self.assertFalse(self.kills(fight) & self.kills(new))
