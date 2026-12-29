"""Parsing a log again: longer copies and the fightlog_reparse command leave its fights as they are."""

from dataclasses import replace
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from fightlog import app_settings
from fightlog.analysis.engagements import pvp_rows
from fightlog.analysis.store import EventStore
from fightlog.models import (
    CombatLog,
    DiscordPost,
    DiscordWebhook,
    Engagement,
    Fight,
    FightChange,
    FightKillmail,
    FightRedirect,
    Participant,
)
from fightlog.services import curation, deletion, ingest, zkb
from fightlog.services.clustering import homes_before
from fightlog.services.rebuild import rebuild_fight

from .test_deletion import combat_log, watch_log
from .test_parser import MISS_OUT
from .utils import (
    ALL_PERMS,
    FIVE_LOGS,
    SAMPLE_LOG,
    fixture_bytes,
    fixture_filename,
    fleet_owner,
    ingest_fixture,
    offline,
    zkill_data,
)

ENEMY_A, ENEMY_B, ENEMY_C = "A[X](Rifter)", "B[Y](Rifter)", "C[Z](Rifter)"


def at(clock: str) -> datetime:
    """A time in the evening of the test logs: "20:30:05"."""
    return datetime.strptime(f"2026-10-25 {clock}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt_timezone.utc)


def event_times(engagement: Engagement) -> list[str]:
    store = EventStore.decode(engagement.store)
    return [f"{datetime.fromtimestamp(t, tz=dt_timezone.utc):%H:%M:%S}" for t in store.column("t")]


class ReparseTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = fleet_owner(permissions=ALL_PERMS)

    def upload(self, n: int, *stretches: tuple[str, str], hits: int = 8) -> CombatLog:
        """Upload, process and rebuild a log of pilot ``n``. More stretches than last time make a longer copy."""
        return self.store(combat_log(f"Pilot {n:03d}", *stretches, hits=hits), f"20261025_195145_{90000000 + n}.txt")

    def store(self, data: bytes, filename: str) -> CombatLog:
        result = ingest.accept_upload(self.user, filename, data)
        self.assertIn(result.status, ("accepted", "replaced"))
        log = CombatLog.objects.get(pk=result.log.pk)
        with offline():
            for fight_id in ingest.process_log(log):
                rebuild_fight(fight_id)
        return log

    def reparse(self) -> None:
        with offline():
            call_command("fightlog_reparse", "--all", "--sync", stdout=StringIO())

    def fight_of(self, log: CombatLog) -> Fight:
        return Fight.objects.get(pk__in=log.engagements.values("fight"))

    def placed(self, log: CombatLog) -> list[tuple[str, str, Fight]]:
        """(first event, last event, fight) of each part of a log."""
        parts = log.engagements.select_related("fight")
        for part in parts:
            times = event_times(part)
            self.assertEqual((part.start_at, part.end_at), (at(times[0]), at(times[-1])))
            self.assertEqual(part.event_count, len(times))
            self.assertLessEqual(part.fight.start_at, part.start_at)
            self.assertGreaterEqual(part.fight.end_at, part.end_at)
        return [(f"{part.start_at:%H:%M:%S}", f"{part.end_at:%H:%M:%S}", part.fight) for part in parts]

    def assertLinksLeadTo(self, fight: Fight, *old_ids: int) -> None:
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(fight.get_absolute_url()).status_code, 200)
        for old_id in old_ids:
            response = self.client.get(reverse("fightlog:fight", args=[old_id]))
            self.assertRedirects(response, fight.get_absolute_url(), 301, fetch_redirect_response=False)


class LongerCopyTest(ReparseTestCase):
    def test_an_edited_fight_keeps_its_choices(self):
        full = fixture_bytes(SAMPLE_LOG)
        name = fixture_filename(SAMPLE_LOG)
        log = self.store(full[: full.index(b"[ 2026.10.25 20:30:")], name)
        fight = Fight.objects.get()
        yagas = fight.participants.filter(corporation_ticker="YAGAS").values_list("key", flat=True).first()
        loki = fight.participants.filter(kind=Participant.Kind.SHIP_ONLY, key__contains="friendly_act").first().key
        curation.rename(fight, "Hole fight", self.user)
        curation.set_notes(fight, "We lost the logi", self.user)
        curation.set_side(fight, [yagas], fight.sides.get(order=0), self.user)
        curation.attribute(fight, loki, "p:Pilot 006", self.user)
        km = next(km for km in zkill_data() if km["killmail_time"].startswith("2026-10-25T20:28"))
        kill = FightKillmail.objects.create(fight=fight, killmail=zkb.save_killmail(km))
        events = log.engagements.get().event_count
        self.store(full, name)
        kept = Fight.objects.get(engagements__log=log, engagements__start_at__lt=at("20:40:00"))
        self.assertEqual((kept.pk, kept.title, kept.notes), (fight.pk, "Hole fight", "We lost the logi"))
        self.assertGreater(sum(kept.engagements.values_list("event_count", flat=True)), events)
        self.assertEqual(kept.participants.get(key=yagas).side.order, 0)
        attributed = kept.participants.get(key=loki)
        self.assertEqual((attributed.attributed_to.name, attributed.attribution_source), ("Pilot 006", "manual"))
        self.assertEqual(kept.fight_killmails.get(), kill)
        self.assertFalse(Fight.objects.filter(engagements__isnull=True).exists())

    def test_an_unedited_fight_keeps_its_link_and_grows(self):
        log = self.upload(1, ("20:19:", ENEMY_A))
        fight = self.fight_of(log)
        self.upload(1, ("20:19:", ENEMY_A), ("20:20:", ENEMY_B), ("23:10:", ENEMY_A))
        first, later = self.placed(log)
        self.assertEqual(first, ("20:19:00", "20:20:07", fight))
        self.assertNotEqual(later[2], fight)
        self.assertEqual(Fight.objects.count(), 2)
        self.assertEqual(Fight.objects.get(pk=fight.pk).end_at, at("20:20:07"))
        self.assertLinksLeadTo(fight)

    def test_a_fight_posted_to_discord_keeps_its_post(self):
        log = self.upload(1, ("20:19:", ENEMY_A))
        fight = self.fight_of(log)
        webhook = DiscordWebhook.objects.create(name="ops", url="https://discord.invalid/1")
        DiscordPost.objects.create(fight=fight, webhook=webhook, user=self.user)
        self.upload(1, ("20:19:", ENEMY_A), ("20:20:", ENEMY_A))
        self.assertEqual(self.fight_of(log), fight)
        self.assertEqual(Fight.objects.count(), 1)

    def test_it_still_merges_the_fights_it_now_connects(self):
        log = self.upload(1, ("20:19:", ENEMY_A))
        other = self.upload(6, ("20:22:", ENEMY_B))
        old_ids = {self.fight_of(log).pk, self.fight_of(other).pk}
        self.assertEqual(len(old_ids), 2)
        self.upload(1, ("20:19:", ENEMY_A), ("20:22:", ENEMY_B))
        merged = Fight.objects.get()
        self.assertEqual(merged.engagements.count(), 2)
        self.assertIn(merged.pk, old_ids)
        self.assertLinksLeadTo(merged, *old_ids - {merged.pk})

    def test_joining_an_edited_fight_leaves_a_redirect(self):
        # The edited fight is never merged into another, so it takes the log. Nothing is left of the log's own fight.
        log = self.upload(1, ("20:19:", ENEMY_A))
        old = self.fight_of(log)
        edited = self.fight_of(self.upload(6, ("20:22:", ENEMY_B)))
        curation.rename(edited, "Second wave", self.user)
        self.upload(1, ("20:19:", ENEMY_A), ("20:22:", ENEMY_B))
        self.assertEqual(self.fight_of(log), edited)
        self.assertEqual([f.title for f in Fight.objects.all()], ["Second wave"])
        self.assertLinksLeadTo(edited, old.pk)

    def test_joining_an_edited_fight_leaves_the_other_logs_where_they_are(self):
        log = self.upload(1, ("20:19:", ENEMY_A))
        old = self.fight_of(self.upload(7, ("20:19:", ENEMY_A)))
        edited = self.fight_of(self.upload(6, ("20:22:", ENEMY_B)))
        curation.rename(edited, "Second wave", self.user)
        self.upload(1, ("20:19:", ENEMY_A), ("20:22:", ENEMY_B))
        self.assertEqual(self.fight_of(log), edited)
        self.assertEqual(old.engagements.count(), 1)
        self.assertFalse(FightRedirect.objects.exists())

    def test_an_edited_fight_is_not_merged_with_a_neighbour(self):
        log = self.upload(1, ("20:19:", ENEMY_A))
        edited = self.fight_of(log)
        curation.set_tags(edited, ["home"], self.user)
        other = self.fight_of(self.upload(6, ("20:22:", ENEMY_B)))
        self.upload(1, ("20:19:", ENEMY_A), ("20:22:", ENEMY_B))
        self.assertEqual(self.fight_of(log), edited)
        self.assertEqual(other.engagements.count(), 1)

    def test_a_new_stretch_next_to_the_old_one_joins_its_fight(self):
        # Apart only because of the short gap. The later stretch has the fight's own pilots to go by.
        with mock.patch.object(app_settings, "FIGHTLOG_ENGAGEMENT_GAP_SECONDS", 20):
            log = self.upload(1, ("20:19:", ENEMY_A))
            fight = self.fight_of(log)
            self.upload(1, ("20:19:", ENEMY_A), ("20:20:", ENEMY_B))
            self.assertEqual([part[2] for part in self.placed(log)], [fight, fight])

    def test_an_earlier_stretch_found_by_a_new_parser_joins_its_fight(self):
        with mock.patch.object(app_settings, "FIGHTLOG_ENGAGEMENT_GAP_SECONDS", 20):
            log = self.upload(1, ("20:19:", ENEMY_A), ("20:20:", ENEMY_B))
            fight = self.fight_of(log)
            log.engagements.get(end_at__lt=at("20:20:00")).delete()  # as if the older parser had missed it
            self.reparse()
            self.assertEqual([part[2] for part in self.placed(log)], [fight, fight])
        self.assertEqual(Fight.objects.count(), 1)

    def test_a_log_without_pvp_any_more_leaves_only_edited_fights(self):
        plain = self.upload(1, ("20:19:", ENEMY_A), ("21:30:", ENEMY_A))
        early, late = Fight.objects.order_by("start_at")
        curation.set_notes(early, "keep me", self.user)
        with mock.patch.object(app_settings, "FIGHTLOG_MIN_PVP_EVENTS", 100):
            self.reparse()
        plain.refresh_from_db()
        self.assertEqual(plain.status, CombatLog.Status.NO_PVP)
        self.assertEqual(list(Fight.objects.all()), [early])
        self.assertEqual(Fight.objects.get().summary, {"empty": True})


class SplitAndMoveTest(ReparseTestCase):
    """What a person arranged by hand is still arranged that way after a re-parse."""

    LONG = [("20:19:", ENEMY_A), ("20:20:", ENEMY_A), ("20:21:", ENEMY_B), ("20:22:", ENEMY_B)]

    def split(self, clock: str = "20:21:00") -> tuple[CombatLog, Fight, Fight]:
        log = self.upload(1, *self.LONG)
        fight = self.fight_of(log)
        return log, fight, curation.split_fight(fight, at(clock), self.user)

    def test_a_split_survives(self):
        for name in FIVE_LOGS[:2]:
            self.store(fixture_bytes(name), fixture_filename(name))
        fight = Fight.objects.get(start_at__lt=at("20:30:00"), end_at__gt=at("20:30:00"))
        cut = at("20:30:00")
        new = curation.split_fight(fight, cut, self.user)

        def rows():
            return {
                f.pk: sorted(
                    (e.log_id, t, n)
                    for e in f.engagements.all()
                    for store in [EventStore.decode(e.store)]
                    for t, n in zip(store.column("t"), store.column("line_no"))
                )
                for f in Fight.objects.all()
            }

        before = rows()
        self.assertTrue(before[fight.pk] and before[new.pk])
        for _ in range(2):
            self.reparse()
            self.assertEqual(rows(), before)
        self.assertLess(max(t for _, t, _ in rows()[fight.pk]), int(cut.timestamp()))
        self.assertGreaterEqual(min(t for _, t, _ in rows()[new.pk]), int(cut.timestamp()))
        for part in Engagement.objects.all():
            self.assertEqual(part.event_count, len(event_times(part)))

    def test_a_split_through_one_second_keeps_that_second_together(self):
        log, fight, new = self.split("20:20:04")
        self.reparse()
        self.assertEqual(self.placed(log), [("20:19:00", "20:20:03", fight), ("20:20:04", "20:22:07", new)])

    def test_each_half_only_knows_its_own_pilots(self):
        log, *halves = self.split()

        def assert_shared_out():
            for part, half, name, clock in zip(log.engagements.all(), halves, "AB", ("20:19:", "20:21:")):
                self.assertEqual(part.actor_keys, [f"p:{name}", "p:Pilot 001"])
                store = EventStore.decode(part.store)
                self.assertEqual({actor["key"] for actor in store.actors}, set(part.actor_keys))
                seen = int(at(f"{clock}00").timestamp())
                self.assertEqual(store.meta["hulls"], [[f"p:{name}", "Rifter", seen, seen + 67]])
                self.assertEqual(set(half.participants.values_list("name", flat=True)), {name, "Pilot 001"})
                half.refresh_from_db()
                self.assertEqual(sum(half.summary["pilots"].values()), 2)

        with offline():
            for half in halves:
                rebuild_fight(half.pk)
        assert_shared_out()
        self.client.force_login(self.user)
        found = self.client.get(reverse("fightlog:index"), {"who": "B"}).context["rows"]
        self.assertEqual([row["fight"] for row in found], halves[1:])
        self.reparse()
        assert_shared_out()

    def test_a_hull_goes_to_the_halves_it_was_seen_in(self):
        """A flew the Rifter until after the cut, and a Loki only before it."""
        loki = "A[X](Loki)"
        log = self.upload(1, ("20:19:", ENEMY_A), ("20:20:", loki), ("20:21:", ENEMY_A), ("20:22:", ENEMY_A))
        curation.split_fight(self.fight_of(log), at("20:21:00"), self.user)
        hulls = [
            [
                (ship, *(f"{datetime.fromtimestamp(t, tz=dt_timezone.utc):%H:%M:%S}" for t in seen))
                for _, ship, *seen in rows
            ]
            for rows in (EventStore.decode(part.store).meta["hulls"] for part in log.engagements.all())
        ]
        first = [("Loki", "20:20:00", "20:20:07"), ("Rifter", "20:19:00", "20:20:07")]
        self.assertEqual(hulls, [first, [("Rifter", "20:21:00", "20:22:07")]])

    def test_misses_on_a_name_no_log_knows_change_no_part(self):
        """Not where it starts and ends, and not what it counts, however often it is stored again."""
        miss = MISS_OUT.format(name="C", weapon="425mm AutoCannon II")
        clocks = ("20:18:50", "20:19:04", "20:20:30", "20:21:00", "20:21:50", "20:22:30")
        lines = combat_log("Pilot 001", *self.LONG).decode().splitlines(keepends=True)
        header = [line for line in lines if not line.startswith("[ ")]
        events = [line for line in lines if line.startswith("[ ")]
        events += [f"[ 2026.10.25 {clock} ] (combat) {miss}\n" for clock in clocks]
        log = self.store("".join(header + sorted(events)).encode(), "20261025_195145_90000001.txt")
        fight = self.fight_of(log)
        new = curation.split_fight(fight, at("20:20:20"), self.user)
        expected = [
            (at("20:19:00"), at("20:20:07"), fight.pk, 16, ["20:19:04"]),
            (at("20:21:00"), at("20:22:07"), new.pk, 16, ["20:21:00", "20:21:50"]),
        ]
        for _ in range(3):
            found = []
            for part in log.engagements.order_by("start_at"):
                pvp = set(pvp_rows(EventStore.decode(part.store)))
                misses = [clock for i, clock in enumerate(event_times(part)) if i not in pvp]
                found.append((part.start_at, part.end_at, part.fight_id, part.event_count, misses))
            self.assertEqual(found, expected)
            self.reparse()
        self.assertFalse(Participant.objects.filter(name="C").exists())

    def test_a_longer_copy_adds_to_the_last_part(self):
        log, fight, new = self.split()
        self.upload(1, *self.LONG, ("20:24:", ENEMY_A))
        self.assertEqual(self.placed(log), [("20:19:00", "20:20:07", fight), ("20:21:00", "20:24:07", new)])
        self.assertEqual(Fight.objects.get(pk=new.pk).end_at, at("20:24:07"))

    def test_new_events_between_two_parts_go_with_the_part_before(self):
        log, fight, new = self.split()
        # As if an older parser had missed the last hits before the split and the first ones after it.
        for part, start, end in ((fight, 0, 10), (new, 3, 16)):
            engagement = part.engagements.get()
            store = EventStore.decode(engagement.store).slice(start, end)
            times = [datetime.fromtimestamp(t, tz=dt_timezone.utc) for t in store.column("t")]
            engagement.store, engagement.start_at, engagement.end_at = store.encode(), times[0], times[-1]
            engagement.save()
        self.reparse()
        self.assertEqual(self.placed(log), [("20:19:00", "20:21:02", fight), ("20:21:03", "20:22:07", new)])

    def test_three_parts_go_back_to_two_fights(self):
        log, fight, new = self.split()
        middle = new
        last = curation.split_fight(middle, at("20:22:00"), self.user)
        curation.move_engagement(last.engagements.get(), fight, self.user)
        self.reparse()
        self.assertEqual(
            self.placed(log),
            [("20:19:00", "20:20:07", fight), ("20:21:00", "20:21:07", middle), ("20:22:00", "20:22:07", fight)],
        )

    def test_a_moved_engagement_stays_where_it_was_moved(self):
        log = self.upload(1, ("20:19:", ENEMY_A), ("21:30:", ENEMY_A))
        self.upload(6, ("20:19:", ENEMY_A))
        early, late = Fight.objects.order_by("start_at")
        curation.move_engagement(log.engagements.get(start_at__lt=at("21:00:00")), late, self.user)
        self.reparse()
        self.assertEqual([part[2] for part in self.placed(log)], [late, late])
        self.assertEqual(early.engagements.count(), 1)
        self.assertEqual(Fight.objects.count(), 2)

    def test_an_edited_and_an_unedited_fight_stay_apart_when_the_log_connects_them(self):
        with mock.patch.multiple(app_settings, FIGHTLOG_ENGAGEMENT_GAP_SECONDS=20, FIGHTLOG_MERGE_TOLERANCE_SECONDS=5):
            log = self.upload(1, ("20:19:", ENEMY_A), ("20:20:", ENEMY_A))
        edited, plain = Fight.objects.order_by("start_at")
        curation.rename(edited, "First wave", self.user)
        self.reparse()
        self.assertEqual(self.placed(log), [("20:19:00", "20:19:07", edited), ("20:20:00", "20:20:07", plain)])

    def test_an_unedited_fight_is_not_drawn_into_an_edited_one_around_it(self):
        """Pilot 006 fought through the lull that split Pilot 001's evening, so his log is all in the first fight."""
        first, second = (tuple((f"20:{m:02d}:", ENEMY_A) for m in minutes) for minutes in ((0, 4, 8), (16, 20, 24)))
        log = self.upload(1, *first, *second)
        edited, plain = Fight.objects.order_by("start_at")
        curation.rename(edited, "First wave", self.user)
        self.assertEqual(self.fight_of(self.upload(6, *first, ("20:12:", ENEMY_A), *second)), edited)
        for _ in range(2):
            self.reparse()
            self.assertEqual([part[2] for part in self.placed(log)], [edited, plain])

    def test_a_fight_between_two_that_were_merged_stays_apart(self):
        fights = [self.fight_of(self.upload(n, (f"20:{m}:", ENEMY_A))) for n, m in ((1, "00"), (6, "14"), (7, "28"))]
        curation.merge_fights([fights[0], fights[2]], self.user)
        self.reparse()
        self.assertEqual(sorted(f.engagements.count() for f in Fight.objects.all()), [1, 2])
        self.assertEqual(fights[1].engagements.get().log.listener_name, "Pilot 006")

    def test_two_unedited_fights_merge_when_the_log_connects_them(self):
        with mock.patch.multiple(app_settings, FIGHTLOG_ENGAGEMENT_GAP_SECONDS=20, FIGHTLOG_MERGE_TOLERANCE_SECONDS=5):
            log = self.upload(1, ("20:19:", ENEMY_A), ("20:20:", ENEMY_A))
            self.upload(6, ("20:19:", ENEMY_A))
            self.upload(7, ("20:20:", ENEMY_A))
        first, second = Fight.objects.order_by("start_at")
        self.assertEqual([first.engagements.count(), second.engagements.count()], [2, 2])
        self.reparse()
        self.assertEqual(self.placed(log), [("20:19:00", "20:20:07", first)])
        self.assertEqual(Fight.objects.get(), first)
        self.assertEqual(first.engagements.count(), 3)
        self.assertLinksLeadTo(first, second.pk)

    def test_names_that_only_the_new_parser_reads_connect_a_fight(self):
        """A log of nothing but reps, whose pilots the old parser had named after their tickers."""
        fight = self.fight_of(self.upload(1, ("20:19:", ENEMY_A), ("20:20:", ENEMY_A)))
        parse = ingest.parse_log

        def old_parser(*args):
            parsed = parse(*args)
            parsed.events = [replace(e, tgt=replace(e.tgt, name="TICK")) for e in parsed.events]
            return parsed

        with mock.patch.object(ingest, "parse_log", old_parser):
            log = self.upload(6, ("20:19:", ENEMY_A))
        old = self.fight_of(log)
        self.assertNotEqual(old, fight)
        self.reparse()
        self.assertEqual(self.fight_of(log), fight)
        self.assertLinksLeadTo(fight, old.pk)

    def test_new_names_draw_no_log_out_of_a_fight_it_shares(self):
        """The edited fight next to it would take one log and leave the other behind."""
        fight = self.fight_of(self.upload(1, ("20:19:", ENEMY_A)))
        curation.rename(fight, "Edited", self.user)
        parse = ingest.parse_log

        def old_parser(*args):
            parsed = parse(*args)
            parsed.events = [replace(e, tgt=replace(e.tgt, name="TICK")) for e in parsed.events]
            return parsed

        with mock.patch.object(ingest, "parse_log", old_parser):
            logs = [self.upload(n, ("20:19:", ENEMY_A)) for n in (6, 7)]
        shared = self.fight_of(logs[0])
        self.assertNotEqual(shared, fight)
        self.reparse()
        self.assertEqual([self.fight_of(log) for log in logs], [shared, shared])

    def test_a_merge_by_hand_during_the_reparse_is_followed(self):
        log = self.upload(1, ("20:19:", ENEMY_A))
        fight = self.fight_of(log)
        other = self.fight_of(self.upload(6, ("21:30:", ENEMY_B)))
        curation.rename(other, "Whole evening", self.user)
        find = ingest.engagements_for_log

        def merge_meanwhile(*args, **kwargs):
            curation.merge_fights([fight, other], self.user)
            return find(*args, **kwargs)

        with mock.patch.object(ingest, "engagements_for_log", side_effect=merge_meanwhile):
            ingest.process_log(log)
        self.assertEqual(self.fight_of(log), other)
        self.assertEqual(Fight.objects.count(), 1)

    def test_an_engagement_that_falls_apart_stays_in_its_fight(self):
        log = self.upload(1, *self.LONG)
        fight = self.fight_of(log)
        with mock.patch.multiple(app_settings, FIGHTLOG_ENGAGEMENT_GAP_SECONDS=20, FIGHTLOG_MERGE_TOLERANCE_SECONDS=5):
            self.reparse()
        self.assertEqual([part[2] for part in self.placed(log)], [fight] * 4)

    def test_a_part_with_nothing_left_in_it_gets_no_engagement(self):
        log, fight, new = self.split()
        last = curation.split_fight(new, at("20:22:00"), self.user)
        log.purged_ranges = [[int(at("20:21:00").timestamp()), int(at("20:21:30").timestamp())]]
        log.save(update_fields=["purged_ranges"])
        self.reparse()
        self.assertEqual(self.placed(log), [("20:19:00", "20:20:07", fight), ("20:22:00", "20:22:07", last)])
        self.assertTrue(Fight.objects.filter(pk=new.pk).exists())  # edited: kept as an empty record

    def test_a_part_too_large_to_store_leaves_no_half_behind(self):
        log, _, _ = self.split()
        with mock.patch.object(app_settings, "FIGHTLOG_MAX_BLOB_BYTES", 10):
            self.reparse()
        log.refresh_from_db()
        self.assertEqual((log.status, log.engagements.count()), (CombatLog.Status.FAILED, 0))


class DeletedPartTest(ReparseTestCase):
    def setUp(self):
        self.log = self.upload(1, ("20:19:", ENEMY_A), ("20:20:", ENEMY_A), ("20:21:", ENEMY_A))
        self.first = self.fight_of(self.log)
        self.second = curation.split_fight(self.first, at("20:20:00"), self.user)

    def test_each_half_of_a_split_stays_visible_or_deleted(self):
        for deleted, visible in ((self.second, self.first), (self.first, self.second)):
            deletion.delete_fight(deleted, self.user)
            self.reparse()
            self.assertEqual(
                self.placed(self.log),
                [("20:19:00", "20:19:07", self.first), ("20:20:00", "20:21:07", self.second)],
            )
            self.assertTrue(Fight.objects.get(pk=deleted.pk).is_deleted)
            self.assertFalse(Fight.objects.get(pk=visible.pk).is_deleted)
            deletion.restore_fight(deleted, self.user)

    def test_a_purged_half_never_comes_back(self):
        third = curation.split_fight(self.second, at("20:21:00"), self.user)
        deletion.delete_fight(self.second, self.user)
        deletion.purge_fight(self.second)
        self.upload(1, ("20:19:", ENEMY_A), ("20:20:", ENEMY_A), ("20:21:", ENEMY_A), ("20:22:", ENEMY_A))
        self.assertEqual(self.placed(self.log), [("20:19:00", "20:19:07", self.first), ("20:21:00", "20:22:07", third)])
        self.assertEqual(Fight.objects.count(), 2)

    def test_what_is_left_next_to_a_purged_half_stays_however_little(self):
        half = curation.split_fight(self.second, at("20:21:05"), self.user)
        deletion.delete_fight(self.second, self.user)
        deletion.purge_fight(self.second)
        for _ in range(2):
            self.assertEqual(half.engagements.get().event_count, 3)
            self.reparse()

    def test_a_new_parser_finds_no_new_fight_next_to_a_purged_one(self):
        """It reads lines right before and after the fight that the old parser had missed."""
        parse, known = ingest.parse_log, range(int(at("20:31:00").timestamp()), int(at("20:32:00").timestamp()))

        def old_parser(*args):
            parsed = parse(*args)
            parsed.events = [e for e in parsed.events if e.t in known or e.t > at("22:00:00").timestamp()]
            return parsed

        with mock.patch.object(ingest, "parse_log", old_parser):
            log = self.upload(6, *[(f"20:{m}:", ENEMY_A) for m in (30, 31, 32)], ("22:40:", ENEMY_A))
        early, late = Fight.objects.filter(engagements__log=log).order_by("start_at")
        deletion.delete_fight(early, self.user)
        deletion.purge_fight(early)
        for _ in range(2):
            self.reparse()
            self.assertEqual(self.placed(log), [("22:40:00", "22:40:07", late)])

    def test_a_longer_copy_goes_on_after_a_purged_fight(self):
        old = [("20:19:", ENEMY_A), ("21:30:", ENEMY_A)]
        log = self.upload(6, *old)
        gone = Fight.objects.latest("start_at")
        deletion.delete_fight(gone, self.user)
        deletion.purge_fight(gone)
        main = self.fight_of(self.upload(7, ("21:32:", ENEMY_A)))
        self.upload(6, *old, ("21:31:", ENEMY_A))
        for _ in range(2):
            self.assertEqual(self.placed(log)[1:], [("21:31:00", "21:31:07", main)])
            self.reparse()

    def test_a_few_stray_shots_after_a_purged_fight_are_no_fight(self):
        old = [("20:19:", ENEMY_A), ("21:30:", ENEMY_A)]
        log = self.upload(6, *old)
        gone = Fight.objects.latest("start_at")
        deletion.delete_fight(gone, self.user)
        deletion.purge_fight(gone)
        stray = combat_log("Pilot 006", ("21:31:", ENEMY_A), hits=3).splitlines(keepends=True)[-3:]
        self.store(combat_log("Pilot 006", *old) + b"".join(stray), "20261025_195145_90000006.txt")
        self.assertEqual([start for start, _, _ in self.placed(log)], ["20:19:00"])

    def test_a_longer_copy_of_a_visible_fight_is_not_pulled_into_a_deleted_one(self):
        deleted = self.fight_of(self.upload(6, ("21:30:", ENEMY_A)))
        deletion.delete_fight(deleted, self.user)
        log = self.upload(7, ("21:30:", ENEMY_C))
        visible = self.fight_of(log)
        self.assertNotEqual(visible, deleted)
        self.upload(7, ("21:30:", ENEMY_C), ("21:31:", ENEMY_A))  # now it has a pilot of the deleted fight
        self.assertEqual(self.fight_of(log), visible)
        self.assertEqual(deleted.engagements.count(), 1)


class NeighbourTest(ReparseTestCase):
    """A fight nobody edited, and a visible one at the same time with a pilot in common."""

    def neighbours(self, change) -> tuple[CombatLog, Fight, Fight]:
        log = self.upload(1, ("20:19:", ENEMY_A))
        fight = self.fight_of(log)
        change(fight)
        self.upload(6, ("20:19:", ENEMY_B))
        bridge = self.upload(7, ("20:19:", ENEMY_A), ("20:20:", ENEMY_B))
        return log, fight, self.fight_of(bridge)

    def check(self, log: CombatLog, fight: Fight, visible: Fight):
        self.assertNotEqual(fight, visible)
        self.reparse()
        self.upload(1, ("20:19:", ENEMY_A), ("20:20:", ENEMY_A))
        self.assertEqual(self.fight_of(log), fight)
        self.assertEqual((fight.engagements.count(), visible.engagements.count()), (1, 2))

    def test_a_deleted_fight_stays_apart(self):
        log, fight, visible = self.neighbours(lambda fight: deletion.delete_fight(fight, self.user))
        self.check(log, fight, visible)
        self.assertTrue(Fight.objects.get(pk=fight.pk).is_deleted)

    def test_a_posted_fight_gets_its_log_back(self):
        def post(fight):
            webhook = DiscordWebhook.objects.create(name="ops", url="https://discord.invalid/1")
            DiscordPost.objects.create(fight=fight, webhook=webhook, user=self.user)
            deletion.delete_fight(fight, self.user)

        log, fight, visible = self.neighbours(post)
        deletion.restore_fight(fight, self.user)
        self.check(log, fight, visible)


class ReparseCommandTest(ReparseTestCase):
    def test_nothing_changes_for_the_reference_fight_in_any_order(self):
        with offline():
            logs, _ = ingest_fixture(self.user, FIVE_LOGS)

        def state():
            return [
                (
                    f.pk,
                    f.title,
                    f.start_at,
                    f.end_at,
                    sorted(f.engagements.values_list("log", "start_at", "event_count")),
                )
                for f in Fight.objects.order_by("pk")
            ]

        before = state()
        for order in (logs, logs[::-1], logs[2:] + logs[:2]):
            affected = set()
            for log in order:
                affected |= ingest.process_log(CombatLog.objects.get(pk=log.pk))
            with offline():
                for fight_id in affected:
                    rebuild_fight(fight_id)
            self.assertEqual(state(), before)
        self.reparse()
        self.assertEqual(state(), before)
        self.assertFalse(FightRedirect.objects.exists() or FightChange.objects.exists())
        self.assertLinksLeadTo(max(Fight.objects.all(), key=lambda f: f.engagements.count()))

    def test_fights_with_one_log_keep_their_ids_in_either_order(self):
        logs = [self.upload(1, ("20:19:", ENEMY_A)), self.upload(6, ("20:19:", ENEMY_B))]
        fights = [self.fight_of(log) for log in logs]
        curation.rename(fights[1], "Second", self.user)
        for order in (logs, logs[::-1]):
            for log in order:
                ingest.process_log(CombatLog.objects.get(pk=log.pk))
            self.assertEqual([self.fight_of(log) for log in logs], fights)
        self.reparse()
        self.assertEqual([self.fight_of(log) for log in logs], fights)
        self.assertEqual(Fight.objects.count(), 2)
        for fight in fights:
            self.assertLinksLeadTo(fight)

    def test_an_observer_log_stays_in_its_fight(self):
        # It names no pilots, so only time would place it, and the other fight covers more of it.
        name = FIVE_LOGS[4]
        log = self.store(fixture_bytes(name), fixture_filename(name))
        engagement = log.engagements.get()
        fight = engagement.fight
        Fight.objects.filter(pk=fight.pk).update(start_at=engagement.end_at)
        wide = engagement.start_at - timedelta(hours=1), engagement.end_at + timedelta(hours=1)
        Fight.objects.create(title="Other", start_at=wide[0], end_at=wide[1], is_curated=False)
        self.reparse()
        self.assertEqual(log.engagements.get().fight, fight)

    def test_a_watcher_and_who_names_them_stay_in_two_fights_from_before(self):
        """Up to 0.4.0 the two were not joined when the watcher was first. Only a new log joins such fights."""
        watched = self.store(watch_log("Pilot 007"), "20261025_195145_90000007.txt")
        with mock.patch("fightlog.services.clustering._sharing", return_value=[]):
            other = self.upload(1, ("20:19:", "Pilot 007[FFEW](Rifter)"))
        fights = [self.fight_of(log) for log in (watched, other)]
        self.assertNotEqual(*fights)
        self.reparse()
        for log in (watched, other, watched):  # in any order
            ingest.process_log(CombatLog.objects.get(pk=log.pk))
        self.assertEqual([self.fight_of(log) for log in (watched, other)], fights)
        # A log that belongs to both does merge them.
        self.upload(6, ("20:19:", "Pilot 007[FFEW](Rifter)"))
        self.assertEqual(Fight.objects.get().engagements.count(), 3)

    def test_deleted_fights_stay_deleted(self):
        log = self.upload(1, ("20:19:", ENEMY_A), ("21:30:", ENEMY_A))
        early, late = Fight.objects.order_by("start_at")
        deletion.delete_fight(early, self.user)
        self.reparse()
        self.assertEqual([part[2] for part in self.placed(log)], [early, late])
        self.assertEqual([f.is_deleted for f in Fight.objects.order_by("start_at")], [True, False])


class HomesBeforeTest(ReparseTestCase):
    """Which fights a stretch goes back to, and where it is cut."""

    def setUp(self):
        self.log = CombatLog.objects.create(listener_name="Pilot 001", sha256="x", raw_gz=b"")
        self.a, self.b = (
            Fight.objects.create(title=title, start_at=at("20:00:00"), end_at=at("20:30:00")) for title in "AB"
        )
        self.previous = [
            self.part(self.a, "20:00:00", "20:05:00"),
            self.part(self.b, "20:05:01", "20:10:00"),
            self.part(self.b, "20:10:01", "20:15:00"),
            self.part(self.a, "20:20:00", "20:25:00"),
        ]

    def part(self, fight: Fight, start: str, end: str) -> Engagement:
        return Engagement(log=self.log, fight=fight, start_at=at(start), end_at=at(end))

    def homes(self, start: str, end: str) -> list[tuple[str, list[int], bool]]:
        found = homes_before(at(start), at(end), self.previous)
        return [(f"{home.start_at:%H:%M:%S}", home.fight_ids, home.stays) for home in found]

    def test_unedited_fights_are_all_candidates(self):
        self.assertEqual(self.homes("19:59:00", "20:30:00"), [("19:59:00", [self.a.pk, self.b.pk], False)])

    def test_one_edited_fight_keeps_all_parts_where_they_were(self):
        Fight.objects.filter(pk=self.b.pk).update(is_curated=True)
        expected = [
            ("20:00:00", [self.a.pk], True),
            ("20:05:01", [self.b.pk], True),
            ("20:20:00", [self.a.pk], True),
        ]
        self.assertEqual(self.homes("19:59:00", "20:30:00"), expected)
        self.assertEqual(self.homes("20:25:00", "20:30:00"), [("20:25:00", [self.a.pk], False)])  # not part of B

    def test_only_what_it_overlaps_counts(self):
        self.assertEqual(self.homes("20:16:00", "20:19:59"), [("20:16:00", [], False)])
        self.assertEqual(self.homes("20:15:00", "20:16:00"), [("20:15:00", [self.b.pk], False)])  # the last second does

    def test_a_merged_fight_is_followed(self):
        merged = curation.merge_fights([self.b, self.a])
        self.assertEqual(merged, self.a)
        self.assertEqual(self.homes("20:06:00", "20:09:00"), [("20:06:00", [self.a.pk], True)])
        self.assertEqual(self.homes("20:00:00", "20:25:00"), [("20:00:00", [self.a.pk], True)])
