"""Services: ingest, clustering, rebuild helpers, curation, zKillboard, Discord, ESI resolution."""

import gzip
import time
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from types import SimpleNamespace
from unittest import mock

import requests
import requests_mock

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from fightlog import app_settings
from fightlog.analysis.sides import guess_sides
from fightlog.models import (
    Alliance,
    AttributionOverride,
    CombatLog,
    CombatLogUpload,
    Corporation,
    DiscordPost,
    DiscordWebhook,
    Engagement,
    Fight,
    FightChange,
    FightRedirect,
    Killmail,
    Participant,
    ResolvedName,
    SideOverride,
    SolarSystem,
)
from fightlog.services import curation, discord, ingest, resolve, zkb
from fightlog.services.analysis import analysis, clear_lru
from fightlog.services.fights import can_edit, is_kept_when_empty
from fightlog.services.rebuild import fleet_periods, mark_stale, rebuild_fight, system_from_logs

from .test_deletion import combat_log, watch_log
from .test_parser import DMG_IN, DMG_OUT, HEADER, log_text
from .utils import (
    FIVE_LOGS,
    SAMPLE_LOG,
    FakeEsi,
    fixture_bytes,
    fixture_filename,
    fleet_owner,
    ingest_fixture,
    make_user,
    offline,
    zkill_data,
)

ENEMY = "Pilot Kilo I[IMBCN](Cenotaph)"


def pvp_log(listener="Pilot 001", minute="20:19:", n=8, label=ENEMY):
    lines = [DMG_OUT.format(n=100 + i, label=label, weapon="425mm AutoCannon II", q="Hits") for i in range(n)]
    data = log_text(*lines, start=f"2026.10.25 {minute}")
    return data.replace(b"Pilot Listener", listener.encode())


class IngestTest(TestCase):
    def setUp(self):
        self.user = fleet_owner()

    def test_rejections(self):
        stranger = make_user("stranger")
        result = ingest.accept_upload(stranger, "20261025_195145_90000001.txt", fixture_bytes(SAMPLE_LOG))
        self.assertEqual(result.status, "rejected")
        self.assertIn("not one of your characters", result.message)
        self.assertFalse(ingest.accept_upload(self.user, "x.txt", b"no header here").ok)
        with mock.patch.object(app_settings, "FIGHTLOG_MAX_UPLOAD_MB", 0):
            self.assertIn("larger", ingest.accept_upload(self.user, "a.txt", b"x").message)

    def test_fc_can_upload_other_peoples_logs(self):
        fc = make_user("fc", permissions=["fightlog.basic_access", "fightlog.upload_any_log"])
        result = ingest.accept_upload(fc, "20261025_195145_90000001.txt", fixture_bytes(SAMPLE_LOG))
        self.assertEqual(result.status, "accepted")

    def test_duplicates_credit_the_second_uploader(self):
        data = fixture_bytes(SAMPLE_LOG)
        first = ingest.accept_upload(self.user, "20261025_195145_90000001.txt", data)
        again = ingest.accept_upload(self.user, "20261025_195145_90000001.txt", data)
        self.assertIn("already uploaded", again.message)
        fc = make_user("fc2", permissions=["fightlog.basic_access", "fightlog.upload_any_log"])
        dup = ingest.accept_upload(fc, "copy.txt", data)
        self.assertEqual((dup.status, dup.log), ("duplicate", first.log))
        self.assertEqual(CombatLogUpload.objects.filter(log=first.log).count(), 2)
        self.assertEqual(first.log.uploader, self.user)

    def test_the_same_log_twice_at_the_same_moment(self):
        data, name = fixture_bytes(SAMPLE_LOG), "20261025_195145_90000001.txt"
        compress, others = gzip.compress, []

        def upload_in_between(content):
            """The other copy is stored after this one was looked for and before it is stored itself."""
            if not others:
                others.append(None)
                others[0] = ingest.accept_upload(self.user, name, data)
            return compress(content)

        with mock.patch("fightlog.services.ingest.gzip.compress", upload_in_between):
            result = ingest.accept_upload(self.user, name, data)
        self.assertEqual(others[0].status, "accepted")
        self.assertEqual((result.status, result.log), ("duplicate", others[0].log))
        self.assertEqual(CombatLogUpload.objects.count(), 1)

    def test_supersede_by_byte_prefix(self):
        data = fixture_bytes(SAMPLE_LOG)
        name = "20261025_195145_90000001.txt"
        partial = data[: len(data) // 2]  # copied mid-write: the last line is cut
        first = ingest.accept_upload(self.user, name, partial)
        self.assertEqual(first.status, "accepted")
        longer = ingest.accept_upload(self.user, name, data)
        self.assertEqual((longer.status, longer.log), ("replaced", first.log))
        shorter = ingest.accept_upload(self.user, name, partial)
        self.assertEqual(shorter.status, "unchanged")
        other = ingest.accept_upload(self.user, name, data.replace(b"Grazes", b"Hits", 1) + b"x")
        self.assertEqual(other.status, "rejected")

    def test_renamed_file_finds_the_listener_by_name(self):
        result = ingest.accept_upload(self.user, "my fight.txt", fixture_bytes(SAMPLE_LOG))
        self.assertEqual(result.log.listener_character_id, 90000001)
        fc = make_user("fc3", permissions=["fightlog.basic_access", "fightlog.upload_any_log"])
        with FakeEsi().patched():
            other = ingest.accept_upload(fc, "renamed.txt", fixture_bytes(FIVE_LOGS[1]))
        self.assertEqual(other.log.listener_character_id, 90000006)

    def test_processing_outcomes(self):
        def session(data, n):
            return data.replace(b"Pilot Listener", b"Pilot 001").replace(b"19:51:45", f"19:51:{n:02d}".encode())

        npc_only = session(
            log_text(
                *[
                    DMG_IN.format(n=5, label="Centii Plague", weapon="", q="Hits").replace(" -  - ", " - ")
                    for _ in range(10)
                ]
            ),
            1,
        )
        log = ingest.accept_upload(self.user, "20261025_195101_90000001.txt", npc_only).log
        ingest.process_log(log)
        log.refresh_from_db()
        self.assertEqual(log.status, CombatLog.Status.NO_PVP)
        self.assertIsNotNone(log.purge_after)
        german = session(log_text(*["{} Schaden an X".format(i) for i in range(30)]), 2)
        log = ingest.accept_upload(self.user, "20261025_195102_90000001.txt", german).log
        ingest.process_log(log)
        log.refresh_from_db()
        self.assertEqual(log.status, CombatLog.Status.REJECTED)
        log = ingest.accept_upload(self.user, "20261025_195103_90000001.txt", session(pvp_log(), 3)).log
        with (
            mock.patch.object(app_settings, "FIGHTLOG_MAX_BLOB_BYTES", 10),
            self.assertLogs("extensions.fightlog", "ERROR") as logs,
        ):
            ingest.process_log(log)
        self.assertIn("limit 10", logs.output[0])
        log.refresh_from_db()
        self.assertEqual((log.status, log.status_message), (CombatLog.Status.FAILED, ingest.TOO_BIG_MESSAGE))
        self.assertEqual(ingest.fight_ids_for_log(log), [])


class UploadAgainTest(TestCase):
    """Uploading a stored log once more gets it going again when its processing failed or never finished."""

    NAME = "20261025_195145_90000001.txt"

    def setUp(self):
        self.user = fleet_owner()
        self.data = fixture_bytes(SAMPLE_LOG)
        self.log = ingest.accept_upload(self.user, self.NAME, self.data).log

    def upload(self, user=None, data: bytes | None = None):
        """The result, and with which options the log was queued again."""
        with mock.patch("fightlog.tasks.process_log.apply_async") as queue:
            with self.captureOnCommitCallbacks(execute=True):
                result = ingest.accept_upload(user or self.user, self.NAME, data or self.data)
        self.log.refresh_from_db()
        return result, queue.mock_calls

    def set(self, status: str, minutes_ago: int = 0) -> None:
        created_at = timezone.now() - timedelta(minutes=minutes_ago)
        CombatLog.objects.update(status=status, status_message=f"was {status}", created_at=created_at)

    def test_a_failed_log(self):
        for data, message in ((self.data, "You already uploaded this log."), (self.data[:-50], "A longer copy of")):
            with self.subTest(message=message):
                self.set(CombatLog.Status.FAILED)
                result, queued = self.upload(data=data)
                self.assertEqual((result.status, result.log, result.ok), ("requeued", self.log, True))
                self.assertTrue(result.message.startswith(message))
                self.assertIn("failed, so it is back in the queue", result.message)
                self.assertEqual(queued, [mock.call(args=[self.log.pk], priority=4)])
                self.assertEqual((self.log.status, self.log.status_message), (CombatLog.Status.PENDING, ""))
                self.assertEqual(self.log.raw_bytes(), self.data)
                self.assertEqual(self.upload(data=data)[1], [])  # once is enough

    def test_a_failed_log_of_somebody_else(self):
        self.set(CombatLog.Status.FAILED)
        fc = make_user("fc", permissions=["fightlog.basic_access", "fightlog.upload_any_log"])
        result, queued = self.upload(fc)
        self.assertEqual((result.status, len(queued)), ("requeued", 1))
        self.assertTrue(result.message.startswith("Already uploaded; credited to you too."))
        self.assertEqual(self.log.uploads.count(), 2)

    def test_a_log_that_got_stuck(self):
        for status in (CombatLog.Status.PENDING, CombatLog.Status.PARSING):
            for data, usual in ((self.data, "duplicate"), (self.data[:-50], "unchanged")):
                with self.subTest(status=status, usual=usual):
                    self.set(status, minutes_ago=59)
                    result, queued = self.upload(data=data)
                    self.assertEqual((result.status, queued), (usual, []))
                    self.set(status, minutes_ago=61)
                    result, queued = self.upload(data=data)
                    self.assertEqual((result.status, len(queued)), ("requeued", 1))
                    self.assertIn("never finished, so it is back in the queue", result.message)

    def test_a_log_that_needs_nothing(self):
        for status in (CombatLog.Status.PARSED, CombatLog.Status.NO_PVP, CombatLog.Status.REJECTED):
            for data, usual in ((self.data, "duplicate"), (self.data[:-50], "unchanged")):
                with self.subTest(status=status, usual=usual):
                    self.set(status, minutes_ago=600)
                    result, queued = self.upload(data=data)
                    self.assertEqual((result.status, queued), (usual, []))
                    self.assertNotIn("queue", result.message)
                    self.assertEqual((self.log.status, self.log.status_message), (status, f"was {status}"))


class ClusteringTest(TestCase):
    WATCHER = "Pilot 007[FFEW](Rifter)"

    def setUp(self):
        self.user = fleet_owner()
        # Analyses are cached by the fight's number and version, which other tests use again.
        for clear in (cache.clear, clear_lru):
            clear()
            self.addCleanup(clear)

    def upload(self, data, name):
        log = ingest.accept_upload(self.user, name, data).log
        ingest.process_log(log)
        return log

    def test_overlapping_logs_sharing_pilots_join(self):
        self.upload(pvp_log("Pilot 001"), "20261025_201900_90000001.txt")
        self.upload(pvp_log("Pilot 006"), "20261025_201900_90000006.txt")
        self.assertEqual(Fight.objects.count(), 1)
        self.upload(pvp_log("Pilot 007", minute="23:10:"), "20261025_231000_90000007.txt")
        self.assertEqual(Fight.objects.count(), 2)

    def test_an_engagement_bridging_two_fights_merges_them_unless_curated(self):
        a = self.upload(pvp_log("Pilot 001", label="A[X](Rifter)"), "20261025_201900_90000001.txt")
        b = self.upload(pvp_log("Pilot 006", label="B[Y](Rifter)"), "20261025_201900_90000006.txt")
        self.assertEqual(Fight.objects.count(), 2)
        fight_a = Fight.objects.get(engagements__log=a)
        curation.rename(fight_a, "Curated", self.user)
        bridge = log_text(
            *[
                DMG_OUT.format(n=1 + i, label=lbl, weapon="425mm AutoCannon II", q="Hits")
                for i, lbl in enumerate(["A[X](Rifter)", "B[Y](Rifter)"] * 4)
            ]
        ).replace(b"Pilot Listener", b"Pilot 007")
        self.upload(bridge, "20261025_201900_90000007.txt")
        self.assertEqual(Fight.objects.count(), 2)  # the curated fight is never absorbed
        self.assertEqual(Fight.objects.get(pk=fight_a.pk).engagements.count(), 2)
        Fight.objects.update(is_curated=False, title_is_manual=False)
        FightChange.objects.all().delete()
        self.upload(bridge.replace(b"Pilot 007", b"Pilot 013"), "20261025_201900_90000013.txt")
        self.assertEqual(Fight.objects.count(), 1)
        self.assertEqual(FightRedirect.objects.count(), 1)
        self.assertTrue(b)

    def test_a_merge_of_fights_hours_apart(self):
        """Another fight in between stays apart, and so do its late logs."""
        stretches = [(clock, "A[X](Rifter)") for clock in ("17:19:", "20:19:", "22:49:")]
        log = self.upload(combat_log("Pilot 001", *stretches), "20261025_195145_90000001.txt")
        first, between, last = Fight.objects.order_by("start_at")
        merged = curation.merge_fights([first, last], self.user)
        self.assertEqual((merged.start_at, merged.end_at), (first.start_at, last.end_at))
        for n, clock in ((6, "20:19:"), (7, "22:49:"), (13, "22:30:"), (70, "21:40:")):
            name = "Pilot 072" if n == 70 else f"Pilot {n:03d}"
            self.upload(combat_log(name, (clock, "A[X](Rifter)")), f"20261025_195145_{90000000 + n}.txt")
        logs = {
            fight: set(fight.engagements.values_list("log__listener_name", flat=True)) for fight in (merged, between)
        }
        # Pilot 013's log is 19 minutes from the merged fight's nearest one. Nothing was going on around Pilot 072's.
        self.assertEqual(logs, {merged: {"Pilot 001", "Pilot 007", "Pilot 013"}, between: {"Pilot 001", "Pilot 006"}})
        alone = Fight.objects.exclude(pk__in=[merged.pk, between.pk]).get()
        self.assertEqual(alone.engagements.get().log.listener_name, "Pilot 072")
        with offline(zkb=True):
            rebuild_fight(merged.pk)
            zkb.link_fight(merged)
            mark_stale([merged.pk])
            rebuild_fight(merged.pk)
        merged.refresh_from_db()
        self.assertEqual((merged.start_at, merged.end_at), (first.start_at, last.end_at))
        shown = analysis(merged, {log.pk}, None, 10, False)
        self.assertEqual((shown["start"], shown["end"]), (merged.start_at.timestamp(), merged.end_at.timestamp()))
        self.assertTrue(curation.split_fight(merged, between.start_at, self.user))
        merged.refresh_from_db()
        self.assertEqual(merged.end_at, first.end_at)

    def test_a_log_that_names_somebody_who_only_watched_joins_them(self):
        """Whichever of the two is uploaded first."""
        watched = watch_log("Pilot 007"), "20261025_195145_90000007.txt"
        names_them = combat_log("Pilot 001", ("20:19:", self.WATCHER)), "20261025_195145_90000001.txt"
        for uploads in ((watched, names_them), (names_them, watched)):
            with self.subTest(first=uploads[0][1]):
                CombatLog.objects.all().delete()
                Fight.objects.all().delete()
                for upload in uploads:
                    self.upload(*upload)
                self.assertNotIn("p:Pilot 007", Engagement.objects.get(log__listener_name="Pilot 007").actor_keys)
                self.assertEqual(Fight.objects.get().engagements.count(), 2)

    def test_a_log_that_names_nobody_of_a_watched_fight_stays_apart(self):
        self.upload(watch_log("Pilot 007"), "20261025_195145_90000007.txt")
        self.upload(combat_log("Pilot 001", ("20:19:", "C[Z](Rifter)")), "20261025_195145_90000001.txt")
        self.assertEqual(Fight.objects.count(), 2)

    def test_a_log_that_names_the_watcher_of_another_fight_links_the_two(self):
        """Unless one of them was edited: that one gets the log then, and nothing is merged."""
        for edited in (None, "watched", "other"):
            with self.subTest(edited=edited):
                CombatLog.objects.all().delete()
                Fight.objects.all().delete()
                logs = {
                    "watched": self.upload(watch_log("Pilot 007"), "20261025_195145_90000007.txt"),
                    "other": self.upload(
                        combat_log("Pilot 006", ("20:19:", "C[Z](Rifter)")), "20261025_195145_90000006.txt"
                    ),
                }
                fights = {name: log.engagements.get().fight for name, log in logs.items()}
                self.assertEqual(Fight.objects.count(), 2)
                if edited:
                    curation.set_notes(fights[edited], "Ours", self.user)
                link = combat_log("Pilot 001", ("20:19:", self.WATCHER), ("20:20:", "C[Z](Rifter)"))
                fight = self.upload(link, "20261025_195145_90000001.txt").engagements.get().fight
                if edited:
                    self.assertEqual(fight, fights[edited])
                    self.assertEqual(Fight.objects.count(), 2)
                    self.assertEqual({name: log.engagements.get().fight for name, log in logs.items()}, fights)
                else:
                    self.assertEqual(Fight.objects.get(), fight)
                    self.assertEqual(fight.engagements.count(), 3)

    def test_observer_logs_join_by_time(self):
        self.upload(pvp_log("Pilot 001"), "20261025_201900_90000001.txt")
        observer = fixture_bytes(FIVE_LOGS[4])
        log = ingest.accept_upload(self.user, fixture_filename(FIVE_LOGS[4]), observer).log
        log.refresh_from_db()
        ingest.process_log(log)
        self.assertEqual(Fight.objects.count(), 1)


class RebuildHelpersTest(TestCase):
    def test_fleet_periods(self):
        context = [
            {"t": 10, "kind": "fleet_invite", "name": "FC"},
            {"t": 20, "kind": "fleet_warp", "name": "FC"},
            {"t": 30, "kind": "regroup", "name": "Boss"},
            {"t": 40, "kind": "fleet_join", "name": "Other FC"},
            {"t": 50, "kind": "fleet_member", "name": "Alt"},
        ]
        periods = fleet_periods(context, 0)
        self.assertEqual(periods[0], (10, 40, {"FC", "Boss"}))
        self.assertEqual(periods[1][2], {"Other FC", "Alt"})
        self.assertEqual(fleet_periods([], None), [])

    def test_system_from_logs(self):
        def log(pk, *lines):
            """``lines``: (time, system), or (time, "hint") for one that only shows up in w-space."""
            kinds = {"hint": {"kind": "wspace_hint"}}
            context = [{"t": t, **kinds.get(what, {"kind": "system", "system": what})} for t, what in lines]
            return SimpleNamespace(pk=pk, context=context)

        def at(epoch):
            return datetime.fromtimestamp(epoch, tz=dt_timezone.utc)

        def system(*stretches):
            return system_from_logs(
                SimpleNamespace(log=log, log_id=log.pk, start_at=at(start), end_at=at(end))
                for log, start, end in stretches
            )

        for context, expected in (
            ([(10000, "Jita")], ("Jita", False)),
            ([(20000, "Jita")], ("Jita", False)),  # the first shot came in the same second
            ([(10000, "Nema"), (15000, "Jita")], ("Jita", False)),
            ([(10000, "Jita"), (20050, "Nema")], ("Jita", False)),
            ([(20050, "Nema")], (None, False)),
            ([(40000, "Nema")], (None, False)),
            ([(10000, "Nema"), (15000, "hint")], (None, True)),
            ([(10000, "Nema"), (20050, "hint")], (None, True)),
            ([(10000, "Nema"), (15000, "hint"), (20050, "Jita")], (None, True)),
            ([(10000, "Nema"), (15000, "hint"), (16000, "Jita")], ("Jita", False)),
            ([(10000, "Jita"), (20101, "hint")], ("Jita", False)),
            ([(18000, "hint")], (None, True)),
            ([(16000, "hint")], (None, False)),  # over an hour earlier, and nothing known since
        ):
            with self.subTest(context):
                self.assertEqual(system((log(1, *context), 20000, 20100)), expected)
        # Each stretch of a log goes by the time it started. However many it has, a log counts once for a system.
        back = log(1, (10000, "Jita"), (20200, "Nema"), (20400, "Jita"))
        self.assertEqual(system((back, 20000, 20100), (back, 20500, 20600)), ("Jita", False))
        moved = log(1, (10000, "Nema"))
        others = [(log(pk, (10000, "Jita")), 20000, 20100) for pk in (2, 3)]
        stretches = [(moved, start, start + 100) for start in (20000, 21000, 22000)]
        self.assertEqual(system(*stretches, *others), ("Jita", False))


class SystemFromLogsTest(TestCase):
    """The system of a fight without killmails, where one pilot was podded and the others fought on."""

    JUMPED_IN = ("20:10:00", "None", "Jumping from Perimeter to Jita")
    AT_HOME = ("20:20:00", "None", "Undocking from Nema X - Moon 6 - Hedion University to Nema solar system.")
    IN_WSPACE = ("20:20:30", "notify", "Local spatial phenomena may cause strange effects on your ship systems.")
    ENEMY = "A[X](Rifter)"

    def setUp(self):
        self.user = fleet_owner()

    def upload(self, number: int, minutes, *lines):
        """A log of Pilot 00x with hits in each of the ``minutes``, and other ``lines``: (time, type, text)."""
        name = f"Pilot 00{number}"
        text = combat_log(name, *((minute, self.ENEMY) for minute in minutes)).decode()
        header = HEADER.replace("Pilot Listener", name)
        body = text.removeprefix(header).splitlines(keepends=True)
        body += [f"[ 2026.10.25 {clock} ] ({kind}) {message}\n" for clock, kind, message in lines]
        data = (header + "".join(sorted(body))).encode("utf-8")
        log = ingest.accept_upload(self.user, f"20261025_195145_9000000{number}.txt", data).log
        ingest.process_log(log)
        return log

    def rebuilt(self) -> Fight:
        with offline():
            return rebuild_fight(Fight.objects.get().pk)

    def test_who_went_home_does_not_take_the_fight_along(self):
        self.upload(1, ["20:19:"], self.JUMPED_IN, self.AT_HOME)
        self.upload(6, ["20:19:", "20:20:", "20:21:"])
        fight = self.rebuilt()
        self.assertEqual((fight.system.name, fight.system_source), ("Jita", Fight.SystemSource.LOG))
        self.assertIn("Jita", fight.title)

    def test_who_left_for_a_wormhole_does_not_take_the_fight_along(self):
        self.upload(1, ["20:19:"], self.JUMPED_IN, self.AT_HOME, self.IN_WSPACE)
        self.upload(6, ["20:19:", "20:20:", "20:21:"])
        fight = self.rebuilt()
        self.assertEqual((fight.system.name, fight.system_source), ("Jita", Fight.SystemSource.LOG))

    def test_an_excluded_log_has_no_say(self):
        log = self.upload(1, ["20:19:"], self.JUMPED_IN)
        self.upload(6, ["20:19:", "20:20:"])
        self.assertEqual(self.rebuilt().system.name, "Jita")
        curation.set_excluded(Fight.objects.get(), log, True, "", self.user)
        fight = self.rebuilt()
        self.assertEqual((fight.system, fight.system_source), (None, Fight.SystemSource.NONE))


class CurationTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = fleet_owner(permissions=["fightlog.basic_access", "fightlog.curate_fights"])
        with offline():
            ingest_fixture(cls.user, [SAMPLE_LOG])

    def setUp(self):
        self.fight = Fight.objects.get()

    def rebuild(self):
        with offline():
            rebuild_fight(self.fight.pk)
        self.fight.refresh_from_db()

    def test_text_edits_mark_the_fight_curated(self):
        curation.rename(self.fight, "Hole fight", self.user)
        curation.set_notes(self.fight, "We lost the logi", self.user)
        curation.set_tags(self.fight, ["#lost", "home", " ", "#lost"], self.user)
        self.fight.refresh_from_db()
        self.assertEqual(self.fight.title, "Hole fight")
        self.assertTrue(self.fight.is_curated)
        self.assertEqual(sorted(self.fight.tags.values_list("name", flat=True)), ["home", "lost"])
        self.rebuild()
        self.assertEqual(self.fight.title, "Hole fight")  # manual titles survive rebuilds

    def test_system(self):
        self.assertFalse(curation.set_system(self.fight, "No Such System", self.user))
        self.assertTrue(curation.set_system(self.fight, "jita", self.user))
        self.fight.refresh_from_db()
        self.assertEqual((self.fight.system.name, self.fight.system_source), ("Jita", "manual"))
        self.rebuild()
        self.assertEqual(self.fight.system.name, "Jita")

    def test_side_override_survives_rebuild(self):
        yagas = list(self.fight.participants.filter(corporation_ticker="YAGAS").values_list("key", flat=True))
        friendly = self.fight.sides.get(order=0)
        curation.set_side(self.fight, yagas, friendly, self.user)
        self.rebuild()
        sides = set(self.fight.participants.filter(corporation_ticker="YAGAS").values_list("side__order", flat=True))
        self.assertEqual(sides, {0})
        self.assertEqual(SideOverride.objects.count(), len(yagas))
        curation.set_side(self.fight, yagas[:1], None, self.user)
        self.rebuild()
        self.assertIsNone(self.fight.participants.get(key=yagas[0]).side)
        curation.rename_side(friendly, "WE", self.user)
        friendly.refresh_from_db()
        self.assertTrue(friendly.name_is_manual)

    def test_attribution_override(self):
        loki = self.fight.participants.filter(kind=Participant.Kind.SHIP_ONLY, key__contains="friendly_act").first()
        self.assertFalse(curation.attribute(self.fight, "p:not-ship-only", "p:Pilot 013", self.user))
        self.assertTrue(curation.attribute(self.fight, loki.key, "p:Pilot 006", self.user))
        self.rebuild()
        loki.refresh_from_db()
        self.assertEqual((loki.attributed_to.name, loki.attribution_source), ("Pilot 006", "manual"))

    def test_a_title_and_system_set_during_a_rebuild_stay(self):
        def edit_meanwhile(*args, **kwargs):
            fight = Fight.objects.get()
            curation.rename(fight, "Hole fight", self.user)
            curation.set_system(fight, "Jita", self.user)
            return guess_sides(*args, **kwargs)

        mark_stale([self.fight.pk])
        with mock.patch("fightlog.services.rebuild.guess_sides", side_effect=edit_meanwhile):
            self.rebuild()
        self.assertTrue(self.fight.is_built)
        self.assertEqual((self.fight.title, self.fight.system.name), ("Hole fight", "Jita"))
        mark_stale([self.fight.pk])
        self.rebuild()
        self.assertEqual((self.fight.title, self.fight.system.name), ("Hole fight", "Jita"))

    def test_a_system_set_during_a_kill_check_stays(self):
        def edit_meanwhile(system_id, *args):
            curation.set_system(Fight.objects.get(), "Jita", self.user)
            return []

        with offline(zkb=True), mock.patch.object(zkb, "fetch_system_kills", side_effect=edit_meanwhile) as asked:
            zkb.link_fight(self.fight)
        asked.assert_called_once()
        self.fight.refresh_from_db()
        self.assertEqual((self.fight.system.name, self.fight.system_source), ("Jita", "manual"))
        self.assertTrue(self.fight.fight_killmails.exists())

    def test_exclude_and_include(self):
        log = CombatLog.objects.get()
        curation.set_excluded(self.fight, log, True, "wrong fight", self.user)
        exclusion = self.fight.log_exclusions.get()
        self.assertEqual((exclusion.log, exclusion.reason, exclusion.user), (log, "wrong fight", self.user))
        curation.set_excluded(self.fight, log, False, "", self.user)
        self.assertFalse(self.fight.log_exclusions.exists())
        self.assertEqual(FightChange.objects.filter(action__in=["exclude", "include"]).count(), 2)

    def test_split_and_merge_back(self):
        at = self.fight.start_at + (self.fight.end_at - self.fight.start_at) / 2
        new = curation.split_fight(self.fight, at, self.user)
        self.assertEqual(Engagement.objects.count(), 2)
        self.assertEqual(Fight.objects.filter(is_curated=True).count(), 2)
        merged = curation.merge_fights([self.fight, new], self.user)
        self.assertEqual(Fight.objects.count(), 1)
        self.assertTrue(FightRedirect.objects.filter(fight=merged).exists())

    def test_merge_semantics(self):
        other = Fight.objects.create(
            title="Other",
            start_at=self.fight.start_at,
            end_at=self.fight.end_at,
            notes="from the other fight",
            title_is_manual=True,
            is_curated=True,
        )
        curation.set_tags(other, ["kept"], self.user)
        webhook = DiscordWebhook.objects.create(name="ops", url="https://discord.invalid/x")
        DiscordPost.objects.create(fight=other, webhook=webhook, user=self.user)
        side = other.sides.create(order=0, name="Us", is_friendly=True)
        SideOverride.objects.create(fight=other, participant_key="p:Someone", side=side)
        absorbed_pk = self.fight.pk
        survivor = curation.merge_fights([self.fight, other], self.user)
        self.fight.pk = absorbed_pk
        self.assertEqual(survivor.pk, other.pk)  # the curated one survives
        self.assertIn("from the other fight", survivor.notes)
        self.assertEqual(survivor.title, "Other")
        self.assertEqual(survivor.discord_posts.count(), 1)
        self.assertTrue(survivor.tags.filter(name="kept").exists())
        self.assertTrue(FightRedirect.objects.filter(old_id=self.fight.pk, fight=survivor).exists())

    def with_everything(self, fight: Fight, word: str, system: str) -> Fight:
        """Give the fight one of all that a merge has to take over, each recognizable by the word."""
        curation.rename(fight, f"{word} title", self.user)
        curation.set_notes(fight, f"{word} notes", self.user)
        curation.set_tags(fight, [f"{word} tag"], self.user)
        self.assertTrue(curation.set_system(fight, system, self.user))
        webhook = DiscordWebhook.objects.create(name=word, url=f"https://discord.invalid/{word}")
        DiscordPost.objects.create(fight=fight, webhook=webhook, user=self.user)
        side = fight.sides.get_or_create(order=0, defaults={"name": "Us", "is_friendly": True})[0]
        log = CombatLog.objects.get()
        for name in ("Both", word):
            SideOverride.objects.create(fight=fight, participant_key=f"p:{name}", side=side if word == "gone" else None)
            AttributionOverride.objects.create(
                fight=fight, log=log, polarity="friendly_act", raw_label=name, participant_key=f"p:{word}"
            )
        fight.refresh_from_db()
        return fight

    def merge_into_this(self, other: Fight) -> Fight:
        other_pk = other.pk
        survivor = curation.merge_fights([self.fight, other], self.user)
        self.assertEqual(survivor.pk, self.fight.pk)  # both are curated, and this one has the log
        self.assertFalse(Fight.objects.filter(pk=other_pk).exists())
        survivor.refresh_from_db()
        return survivor

    def test_a_merge_takes_over_all_that_the_other_fight_had(self):
        curation.set_tags(self.fight, ["kept tag"], self.user)
        curation.set_system(self.fight, "Amarr", self.user)
        Fight.objects.filter(pk=self.fight.pk).update(system_source="log")  # not set by hand: the other one wins
        times = {"start_at": self.fight.start_at, "end_at": self.fight.end_at}
        other = self.with_everything(Fight.objects.create(title="Fight", **times), "gone", "Jita")
        FightRedirect.objects.create(old_id=999999, fight=other)  # from a merge before this one
        other_pk, changes = other.pk, set(other.changes.values_list("pk", flat=True))
        self.assertGreaterEqual(len(changes), 4)

        survivor = self.merge_into_this(other)
        self.assertEqual((survivor.title, survivor.title_is_manual), ("gone title", True))
        self.assertIn("gone notes", survivor.notes)
        self.assertEqual(set(survivor.tags.values_list("name", flat=True)), {"kept tag", "gone tag"})
        self.assertEqual((survivor.system.name, survivor.system_source), ("Jita", "manual"))
        self.assertEqual(survivor.discord_posts.get().webhook.name, "gone")
        self.assertLessEqual(changes, set(survivor.changes.values_list("pk", flat=True)))
        self.assertEqual(set(survivor.redirects.values_list("old_id", flat=True)), {999999, other_pk})
        overrides = survivor.side_overrides.values_list("participant_key", "side__fight", "side__order")
        self.assertEqual(set(overrides), {("p:Both", survivor.pk, 0), ("p:gone", survivor.pk, 0)})
        attributions = survivor.attribution_overrides.values_list("raw_label", "participant_key")
        self.assertEqual(set(attributions), {("Both", "p:gone"), ("gone", "p:gone")})

    def test_a_merge_keeps_what_the_surviving_fight_had(self):
        self.with_everything(self.fight, "kept", "Amarr")
        times = {"start_at": self.fight.start_at, "end_at": self.fight.end_at}
        other = self.with_everything(Fight.objects.create(title="Fight", **times), "gone", "Jita")

        survivor = self.merge_into_this(other)
        self.assertEqual((survivor.title, survivor.title_is_manual), ("kept title", True))
        self.assertEqual((survivor.system.name, survivor.system_source), ("Amarr", "manual"))
        self.assertTrue(survivor.notes.startswith("kept notes"))
        self.assertIn("gone notes", survivor.notes)
        self.assertEqual(set(survivor.tags.values_list("name", flat=True)), {"kept tag", "gone tag"})
        self.assertEqual(survivor.discord_posts.count(), 2)
        # Where both say something about the same pilot or ship, this fight's word counts.
        overrides = survivor.side_overrides.values_list("participant_key", "side__order")
        self.assertEqual(set(overrides), {("p:Both", None), ("p:kept", None), ("p:gone", 0)})
        attributions = survivor.attribution_overrides.values_list("raw_label", "participant_key")
        self.assertEqual(set(attributions), {("Both", "p:kept"), ("kept", "p:kept"), ("gone", "p:gone")})

    def test_move_engagement(self):
        target = Fight.objects.create(title="T", start_at=self.fight.start_at, end_at=self.fight.end_at)
        curation.move_engagement(self.fight.engagements.get(), target, self.user)
        self.assertEqual(target.engagements.count(), 1)

    def test_delete_log_and_empty_fights(self):
        log = CombatLog.objects.get()
        stranger = make_user("nobody")
        self.assertFalse(curation.can_delete_log(stranger, log))
        self.assertTrue(curation.can_delete_log(self.user, log))
        curation.delete_log(log, self.user)
        self.assertFalse(is_kept_when_empty(self.fight))
        self.rebuild_deleted()

    def rebuild_deleted(self):
        with offline():
            self.assertIsNone(rebuild_fight(self.fight.pk))
        self.assertFalse(Fight.objects.filter(pk=self.fight.pk).exists())

    def test_curated_empty_fights_are_kept(self):
        curation.set_notes(self.fight, "keep me", self.user)
        curation.delete_log(CombatLog.objects.get(), self.user)
        with offline():
            rebuild_fight(self.fight.pk)
        self.fight.refresh_from_db()
        self.assertEqual(self.fight.summary, {"empty": True})

    def test_can_edit(self):
        self.assertTrue(can_edit(self.user, self.fight))
        member = make_user("member")
        self.assertFalse(can_edit(member, self.fight))


class ZkbTest(TestCase):
    def setUp(self):
        cache.delete(zkb.RETRY_AT_KEY)
        cache.delete(zkb.LAST_REQUEST_KEY)

    def test_zkb_get(self):
        with requests_mock.Mocker() as m:
            m.get("https://zkillboard.com/api/characterID/1/page/1/", json=[{"killmail_id": 1}])
            self.assertEqual(zkb.zkb_get("characterID/1/page/1"), [{"killmail_id": 1}])
            self.assertIn("ffew-fightlog", m.last_request.headers["User-Agent"])
            m.get("https://zkillboard.com/api/x/", status_code=429, headers={"Retry-After": "3"})
            with self.assertRaises(zkb.ZkbRateLimited):
                zkb.zkb_get("x")
            with self.assertRaises(zkb.ZkbRateLimited):
                zkb.zkb_get("characterID/1/page/1")  # still inside the cooldown
            cache.delete(zkb.RETRY_AT_KEY)
            m.get("https://zkillboard.com/api/y/", json={"error": "not a list"})
            self.assertEqual(zkb.zkb_get("y"), [])

    def test_retry_after(self):
        now = datetime(2026, 10, 25, 20, 19, tzinfo=dt_timezone.utc).timestamp()
        for header, seconds in (
            ("3", 3),
            ("0", 1),
            ("-5", 1),
            ("Sun, 25 Oct 2026 20:20:30 GMT", 90),
            ("Sunday, 25-Oct-26 20:20:30 GMT", 90),  # an old format that still counts
            ("Sun, 25 Oct 2026 20:00:00 GMT", 1),  # over already
            ("Mon, 26 Oct 2026 20:19:00 GMT", 1800),  # too long: Redis would deliver the retry twice
            ("86400", 1800),
            ("9" * 5000, 10),
            ("soon", 10),
            ("1.5", 10),
            ("", 10),
            (None, 10),
        ):
            with self.subTest(header=header and header[:40]), requests_mock.Mocker() as m:
                cache.clear()
                headers = {} if header is None else {"Retry-After": header}
                m.get("https://zkillboard.com/api/x/", status_code=429, headers=headers)
                with mock.patch("fightlog.services.zkb.time.time", return_value=now):
                    with self.assertRaises(zkb.ZkbRateLimited) as limited:
                        zkb.zkb_get("x")
                    with self.assertRaises(zkb.ZkbRateLimited):
                        zkb.zkb_get("y")  # the others wait too
                self.assertEqual(limited.exception.retry_at - now, seconds)

    def test_fetch_paths(self):
        start = datetime(2026, 10, 25, 20, 19, tzinfo=dt_timezone.utc)
        paths = []

        def fake(path):
            paths.append(path)
            return [{"killmail_id": 1, "killmail_time": "2026-10-25T19:00:00Z"}] * (200 if "page/1" in path else 0)

        with mock.patch("fightlog.services.zkb.zkb_get", fake):
            zkb.fetch_entity_kills("character", 5, start, start + timedelta(days=1))
            zkb.fetch_entity_kills("alliance", 7, start, start + timedelta(days=30))
        self.assertTrue(paths[0].startswith("characterID/5/pastSeconds/"))
        self.assertTrue(any(p.startswith("allianceID/7/year/2026/month/10") for p in paths))

    def test_save_and_select(self):
        kms = zkill_data()
        km = zkb.save_killmail(kms[0])
        self.assertIsInstance(km, Killmail)
        self.assertIsNone(zkb.save_killmail({"killmail_id": None}))
        participants = {a.get("character_id") for k in kms for a in k["attackers"]} - {None}
        start = datetime(2026, 10, 25, 20, 19, 25, tzinfo=dt_timezone.utc)
        end = datetime(2026, 10, 25, 20, 41, 20, tzinfo=dt_timezone.utc)
        core, related, system = zkb.select_kills(kms, participants, [(start, end)])
        self.assertEqual(system, 31001176)
        self.assertTrue(core)
        self.assertTrue(related)


class DiscordTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = fleet_owner()
        with offline():
            ingest_fixture(cls.user, [SAMPLE_LOG])
        cls.webhook = DiscordWebhook.objects.create(name="ops", url="https://discord.invalid/api/webhooks/1/x")

    def post(self):
        return DiscordPost.objects.create(fight=Fight.objects.get(), webhook=self.webhook, user=self.user)

    @override_settings(SITE_URL="https://auth.example.com")
    def test_message(self):
        message = discord.build_message(Fight.objects.get())
        embed = message["embeds"][0]
        self.assertTrue(embed["url"].startswith("https://auth.example.com/fightlog/fight/"))
        self.assertIn("Top damage", embed["description"])
        self.assertTrue(embed["fields"])
        self.assertEqual(discord._isk(2.5e9), "2.5b")
        self.assertEqual(discord._isk(12), "12")

    def test_send(self):
        with requests_mock.Mocker() as m:
            m.post(self.webhook.url, json={"id": "123"})
            post = discord.send(self.post())
            self.assertEqual((post.status, post.message_id), (DiscordPost.Status.SENT, "123"))
            self.assertEqual(m.last_request.qs, {"wait": ["true"]})
            m.post(self.webhook.url, status_code=429, json={"retry_after": 1.5})
            with self.assertRaises(discord.DiscordRateLimited):
                discord.send(self.post())
            m.post(self.webhook.url, status_code=404, text="Unknown Webhook")
            failed = discord.send(self.post())
            self.assertEqual(failed.status, DiscordPost.Status.FAILED)


class ResolveTest(TestCase):
    def test_names_are_cached(self):
        fake = FakeEsi()
        with fake.patched():
            first = resolve.resolve_names(["Pilot 001", "Nobody At All", ""])
            calls = fake.calls
            again = resolve.resolve_names(["Pilot 001"])
        self.assertEqual(first["Pilot 001"].character_id, 90000001)
        self.assertEqual(first["Pilot 001"].corporation_id, 840323545)
        self.assertIsNone(first["Nobody At All"].character_id)
        self.assertEqual(again["Pilot 001"].character_id, 90000001)
        self.assertEqual(fake.calls, calls)
        self.assertEqual(resolve.resolve_names([]), {})

    def test_a_pilot_first_seen_on_a_killmail_gets_his_corporation_when_it_is_needed(self):
        with FakeEsi().patched() as fake:
            resolve.resolve_character_ids([90000001])
            self.assertIsNone(ResolvedName.objects.get(name="Pilot 001").corporation_id)
            with mock.patch.object(resolve, "esi_affiliations", side_effect=RuntimeError("down")):
                self.assertIsNone(resolve.resolve_names(["Pilot 001"])["Pilot 001"].corporation_id)
            found = resolve.resolve_names(["Pilot 001"])["Pilot 001"]
            calls = fake.calls
            again = resolve.resolve_names(["Pilot 001"])["Pilot 001"]
        for row in (found, again, ResolvedName.objects.get(name="Pilot 001")):
            self.assertEqual((row.character_id, row.corporation_id, row.alliance_id), (90000001, 840323545, 99011699))
        self.assertEqual(fake.calls, calls)

    def test_only_an_outage_is_noted(self):
        class Answer(Exception):
            def __init__(self, status_code):
                super().__init__(status_code)
                self.status_code = status_code

        def noted(error) -> list[str]:
            down = mock.Mock(side_effect=error)
            names = ("universe_ids", "universe_names", "affiliations", "corporation", "alliance", "system")
            with mock.patch.multiple(resolve, **{f"esi_{name}": down for name in names}):
                with resolve.noting_failures() as failed:
                    resolve.resolve_names(["Pilot 001"])
                    resolve.resolve_character_ids([1])
                    resolve.corporations([1])
                    resolve.alliances([2])
                    resolve.solar_system(39999997)
                resolve.corporations([3])  # nobody asks any more
            return failed

        everything = ["name", "ID", "corporation 1", "alliance 2", "system 39999997"]
        for error in (requests.ConnectionError("down"), Answer(502), Answer(420), Answer(429)):
            self.assertEqual(noted(error), everything, error)
        for error in (Answer(400), Answer(404)):
            self.assertEqual(noted(error), [], error)
        # An old answer about a corporation or an alliance is good enough.
        long_ago = timezone.now() - timedelta(days=60)
        Corporation.objects.create(id=1, ticker="OLD", name="Old", fetched_at=long_ago)
        Alliance.objects.create(id=2, ticker="OLD", name="Old", fetched_at=long_ago)
        self.assertEqual(noted(Answer(502)), ["name", "ID", "system 39999997"])

    def test_failures_are_tolerated(self):
        def boom(*args, **kwargs):
            raise requests.ConnectionError("down")

        with mock.patch.multiple(
            "fightlog.services.resolve",
            esi_universe_ids=boom,
            esi_universe_names=boom,
            esi_corporation=boom,
            esi_alliance=boom,
            esi_affiliations=boom,
        ):
            self.assertEqual(resolve.resolve_names(["X"]), {})
            self.assertEqual(resolve.resolve_character_ids([1]), {})
            self.assertEqual(resolve.corporations([1]), {})
            self.assertEqual(resolve.alliances([1]), {})
        with mock.patch("fightlog.services.resolve.esi_affiliations", boom), FakeEsi().patched() as fake:
            fake.affiliations = boom
            self.assertTrue(resolve.resolve_names(["Pilot 006"]))

    def test_ids_corps_alliances(self):
        with FakeEsi().patched():
            names = resolve.resolve_character_ids([90000001, 1])
            self.assertEqual(names, {90000001: "Pilot 001"})
            self.assertEqual(resolve.resolve_character_ids([]), {})
            self.assertEqual(resolve.corporations([840323545])[840323545].ticker, "FFEW")
            self.assertEqual(resolve.alliances([99011699])[99011699].ticker, "WEFEW")
        self.assertTrue(Corporation.objects.exists() and Alliance.objects.exists())
        self.assertTrue(ResolvedName.objects.filter(character_id=90000001).exists())

    def test_systems(self):
        hole = resolve.solar_system(31001176)
        self.assertTrue(hole.is_wspace)
        self.assertTrue(hole.region_name)
        self.assertIsNone(resolve.solar_system(None))
        self.assertIsNone(resolve.solar_system_by_name("Nowhere"))
        with mock.patch.multiple(
            "fightlog.services.resolve",
            esi_system=lambda i: {"name": "New", "security_status": 0.5, "constellation_id": 2},
            esi_constellation=lambda i: {"region_id": 3},
            esi_region=lambda i: {"name": "R"},
        ):
            system = resolve.solar_system(39999999)
        self.assertEqual((system.name, system.region_name), ("New", "R"))
        with mock.patch("fightlog.services.resolve.esi_system", side_effect=RuntimeError):
            self.assertIsNone(resolve.solar_system(39999998))
        self.assertEqual(SolarSystem.objects.count(), 2)

    def test_plain(self):
        class Model:
            def model_dump(self):
                return {"a": 1}

        self.assertEqual(resolve._plain([Model(), {"b": Model()}]), [{"a": 1}, {"b": {"a": 1}}])


__all__ = ["time"]
