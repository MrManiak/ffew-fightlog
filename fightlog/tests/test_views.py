"""Views: permissions, pages, JSON API, upload, curation POSTs, Discord and allies."""

import json
import random
import re
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from itertools import combinations
from unittest import mock

from django.contrib.messages import get_messages
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from fightlog.auth_hooks import FightlogMenuItem, register_menu, register_urls
from fightlog.forms import FightSearchForm
from fightlog.models import (
    Alliance,
    CombatLog,
    CombatLogUpload,
    Corporation,
    DiscordPost,
    DiscordWebhook,
    Engagement,
    Fight,
    FightChange,
    FightRedirect,
    FriendlyEntity,
    Participant,
    ParticipantShip,
    Side,
    SolarSystem,
    Tag,
)
from fightlog.services import curation, deletion, zkb
from fightlog.services.rebuild import rebuild_fight
from fightlog.views.fights import _search

from .utils import (
    ALL_PERMS,
    FIVE_LOGS,
    SAMPLE_LOG,
    FakeEsi,
    fixture_bytes,
    fixture_filename,
    fleet_owner,
    ingest_fixture,
    make_user,
    offline,
)


class ViewTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = fleet_owner(permissions=["fightlog.basic_access"])
        with offline():
            ingest_fixture(cls.owner, [SAMPLE_LOG, FIVE_LOGS[1]])
        cls.fight = max(Fight.objects.all(), key=lambda f: f.engagements.count())
        cls.member = make_user("member")
        cls.curator = make_user("curator", permissions=ALL_PERMS)
        cls.outsider = make_user("outsider", permissions=[])

    def login(self, user):
        self.client.force_login(user)


class PermissionTest(ViewTestCase):
    def test_pages_need_basic_access(self):
        urls = [
            reverse("fightlog:index"),
            reverse("fightlog:fight", args=[self.fight.pk]),
            reverse("fightlog:upload"),
            reverse("fightlog:my_logs"),
            reverse("fightlog:help"),
            reverse("fightlog:api_analysis", args=[self.fight.pk]),
        ]
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 302, url)
        self.login(self.outsider)
        for url in urls:
            self.assertNotEqual(self.client.get(url).status_code, 200, url)
        self.login(self.member)
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 200, url)
        self.assertNotEqual(self.client.get(reverse("fightlog:friendlies")).status_code, 200)

    def test_menu_item(self):
        request = RequestFactory().get("/")
        request.user = self.member
        self.assertIn("Fight Logs", FightlogMenuItem().render(request))
        request.user = self.outsider
        self.assertEqual(FightlogMenuItem().render(request), "")
        self.assertIsInstance(register_menu(), FightlogMenuItem)
        self.assertTrue(register_urls())


class PagesTest(ViewTestCase):
    def test_fight_list_and_filters(self):
        self.login(self.member)
        url = reverse("fightlog:index")
        page = self.client.get(url)
        self.assertContains(page, self.fight.title)
        for query, hit in (
            ({"who": "IMBCN"}, True),
            ({"who": "WEFEW"}, True),
            ({"who": "Pilot 001"}, True),
            ({"who": "nobody"}, False),
            ({"ship": "Sleipnir"}, True),
            ({"ship": "Avatar"}, False),
            ({"text": "WEFEW"}, True),
            ({"min_pilots": "500"}, False),
            ({"ours": "on"}, True),
            ({"date_from": "2026-10-26"}, False),
            ({"date_to": "2026-10-26", "date_from": "2026-10-25"}, True),
            ({"uploader": "owner"}, True),
            ({"system": "Jita"}, False),
            ({"date_from": "not a date"}, True),
        ):
            response = self.client.get(url, query)
            self.assertEqual(self.fight.title in response.content.decode(), hit, query)

    def test_fight_detail(self):
        self.login(self.member)
        response = self.client.get(reverse("fightlog:fight", args=[self.fight.pk]))
        self.assertContains(response, "fight-config")
        self.assertContains(response, "Pilot 001")
        self.assertNotContains(response, "Edit this fight")
        self.login(self.owner)
        self.assertContains(self.client.get(reverse("fightlog:fight", args=[self.fight.pk])), "Edit this fight")
        self.assertEqual(self.client.get(reverse("fightlog:fight", args=[999999])).status_code, 404)
        FightRedirect.objects.create(old_id=424242, fight=self.fight)
        moved = self.client.get(reverse("fightlog:fight", args=[424242]))
        self.assertEqual(moved.status_code, 301)

    def fight_at(self, hours: float, length: float = 0.25, owned: bool = False) -> Fight:
        """A fight that starts so many hours after this one ended, or ended so many (negative) before it started.

        ``owned``: the owner uploaded a log of it.
        """
        start = self.fight.end_at + timedelta(hours=hours)
        if hours < 0:
            start = self.fight.start_at + timedelta(hours=hours - length)
        fight = Fight.objects.create(title=f"{hours} h", start_at=start, end_at=start + timedelta(hours=length))
        if owned:
            log = self.fight.engagements.first().log
            Engagement.objects.create(log=log, fight=fight, start_at=start, end_at=fight.end_at, store=b"")
        return fight

    def offered(self, fight: Fight | None = None, user=None) -> list[Fight]:
        """The fights in the lists of the merge and the move form."""
        self.login(user or self.curator)
        page = self.client.get((fight or self.fight).get_absolute_url())
        return list(page.context["other_fights"])

    def test_fights_that_do_not_overlap_can_be_merged(self):
        skirmish = self.fight_at(0.2, owned=True)
        self.login(self.owner)
        for fight, other in ((self.fight, skirmish), (skirmish, self.fight)):
            page = self.client.get(fight.get_absolute_url())
            for action in ("merge", "move"):
                self.assertContains(page, reverse("fightlog:edit", args=[fight.pk, action]))
            time = f"{other.start_at:%Y-%m-%d %H:%M}–{other.end_at:%H:%M}"
            option = f'<option value="{other.pk}">#{other.pk} {other.title} ({time})</option>'
            self.assertContains(page, option, count=2, html=True)

    def test_the_nearest_fights_are_offered_first(self):
        late, early, soon = self.fight_at(5.9), self.fight_at(-5.8), self.fight_at(0.5)
        self.fight_at(6.1), self.fight_at(-6.1)
        during = self.fight_at(-0.1, length=1)
        deleted = self.fight_at(0.2)
        Fight.objects.filter(pk=deleted.pk).update(deleted_at=deleted.start_at)
        self.assertEqual(self.offered(), [during, soon, early, late])
        for n in range(30):
            self.fight_at(1 + n / 100)
        offered = self.offered()
        self.assertEqual((len(offered), offered[:2]), (20, [during, soon]))
        self.assertNotIn(late, offered)

    def test_only_fights_the_user_may_edit_are_offered(self):
        skirmish = self.fight_at(0.2, owned=True)
        strangers = self.fight_at(-0.1, length=1)
        self.assertEqual(self.offered(user=self.owner), [skirmish])
        self.assertEqual(self.offered(), [strangers, skirmish])

    def test_the_other_half_of_a_split_is_always_offered(self):
        with offline():
            half = curation.split_fight(self.fight, self.fight.start_at + timedelta(minutes=5), self.curator)
        for n in range(30):
            self.fight_at(1 + n / 100)
        later = self.fight.start_at + timedelta(days=2)
        Fight.objects.filter(pk=half.pk).update(start_at=later, end_at=later)
        for fight, other in ((self.fight, half), (half, self.fight)):
            self.assertIn(other, self.offered(fight))
            self.assertFalse(curation.is_too_far(fight, other))
        # Merged into another one since, it is offered as that one.
        survivor = Fight.objects.create(title="s", start_at=later, end_at=later, is_curated=True)
        half.engagements.all().delete()
        with offline():
            survivor = curation.merge_fights([half, survivor], self.curator)
        absorbed = FightRedirect.objects.get().old_id
        self.assertIn(survivor, self.offered())
        self.assertNotIn(absorbed, [fight.pk for fight in self.offered()])
        Fight.objects.filter(pk=survivor.pk).update(deleted_at=later)
        self.assertNotIn(survivor, self.offered())

    def test_the_forms_are_there_when_there_is_nothing_to_offer(self):
        self.login(self.owner)
        page = self.client.get(self.fight.get_absolute_url())
        for action in ("merge", "move"):
            self.assertContains(page, reverse("fightlog:edit", args=[self.fight.pk, action]))
        self.assertContains(page, 'name="number"', count=2)
        self.assertContains(page, "There is no fight within 6 hours that you may edit.")

    def test_more_fights_nearby_take_no_more_queries(self):
        def queries(user) -> int:
            self.login(user)
            with CaptureQueriesContext(connection) as captured:
                self.assertEqual(self.client.get(self.fight.get_absolute_url()).status_code, 200)
            return len(captured)

        # Twice, because Alliance Auth caches some things at the first request.
        before = {user: queries(user) for _ in range(2) for user in (self.owner, self.curator)}
        for n in range(15):
            self.fight_at(n / 10, owned=True)
        self.assertEqual(len(self.offered(user=self.owner)), 15)
        self.assertEqual({user: queries(user) for user in before}, before)

    def test_help_upload_and_my_logs(self):
        self.login(self.owner)
        self.assertContains(self.client.get(reverse("fightlog:help")), "overview ship label")
        self.assertContains(self.client.get(reverse("fightlog:upload")), "dropzone")
        self.assertContains(self.client.get(reverse("fightlog:my_logs")), "Pilot 001")
        self.login(self.member)
        self.assertContains(self.client.get(reverse("fightlog:my_logs")), "haven't uploaded")

    def test_search_by_the_name_of_a_corporation_or_alliance(self):
        self.login(self.member)
        pilots = self.fight.participants.all()
        corps = Corporation.objects.filter(pk__in=pilots.values("corporation_id"))
        alliances = Alliance.objects.filter(pk__in=pilots.values("alliance_id"))
        names = [org.name for org in [*corps, *alliances]]
        self.assertGreater(len(names), 10)
        found = {
            name
            for name in names
            if self.fight in self.client.get(reverse("fightlog:index"), {"who": name.upper()}).context["page"]
        }
        self.assertEqual(found, set(names))


class FightSearchTest(TestCase):
    """The filters of the fight list."""

    START = datetime(2026, 10, 1, tzinfo=dt_timezone.utc)

    @classmethod
    def setUpTestData(cls):
        cls.users = {name: make_user(name, [(100 + i, f"{name} Prime")]) for i, name in enumerate(("anna", "boris"))}
        cls.systems = [
            SolarSystem.objects.create(id=i, name=name, region_name=region)
            for i, name, region in ((1, "Jita", "The Forge"), (2, "Perimeter", "The Forge"), (3, "Amarr", "Domain"))
        ]
        cls.tags = [Tag.objects.create(name=name) for name in ("home", "lost")]

    def add_fight(self, pilots=(), uploaders=(), tags=(), **fields):
        """``pilots``: a dict of fields for each participant, with ``flew`` for the ships and ``on`` for the side."""
        start = fields.pop("start_at", self.START)
        fight = Fight.objects.create(**{"title": "Brawl", "start_at": start, "end_at": start, **fields})
        fight.tags.set(tags)
        sides = {
            name: Side.objects.create(fight=fight, name=name, order=order, is_friendly=not order)
            for order, name in enumerate(("We", "They"))
        }
        for n, pilot in enumerate(pilots):
            pilot = {"name": f"Pilot {n}", **pilot}
            ships = pilot.pop("flew", ())
            side = sides.get(pilot.pop("on", None))
            participant = Participant.objects.create(fight=fight, key=f"p:{n}", side=side, **pilot)
            ParticipantShip.objects.bulk_create(ParticipantShip(participant=participant, type_name=s) for s in ships)
        for user in uploaders:
            log = CombatLog.objects.create(listener_name="x", sha256=f"{fight.pk} {user}", raw_gz=b"")
            log.uploads.create(user=user)
            for _ in range(2):
                Engagement.objects.create(log=log, fight=fight, start_at=start, end_at=start, store=b"")
        return fight

    def search(self, **query):
        form = FightSearchForm(query)
        self.assertTrue(form.is_valid(), form.errors)
        return sorted(_search(form).values_list("pk", flat=True))

    def test_every_combination_of_filters(self):
        rng = random.Random(38)
        fights = []
        for _ in range(60):
            fight = {
                "start_at": self.START + timedelta(hours=rng.randrange(24 * 4)),
                "system": rng.choice([*self.systems, None]),
                "title": rng.choice(["Brawl", "Home defence", "Gate camp"]),
                "notes": rng.choice(["", "We lost it"]),
                "deleted_at": rng.choice([None, None, None, self.START]),
                "tags": rng.sample(self.tags, rng.randrange(3)),
                "uploaders": rng.sample(list(self.users.values()), rng.randrange(3)),
                "pilots": [
                    {
                        "name": rng.choice(["Ann", "Bob", "ABC"]),
                        "corporation_ticker": rng.choice(["", "ABC", "DEF"]),
                        "alliance_ticker": rng.choice(["", "XYZ", "DEF"]),
                        "kind": rng.choice(
                            [Participant.Kind.PILOT, Participant.Kind.PILOT, Participant.Kind.SHIP_ONLY]
                        ),
                        "is_aa_member": rng.random() < 0.15,
                        "on": rng.choice(["We", "They", "They", "They", None]),
                        "flew": rng.sample(["Loki", "Sabre", "Capsule"], rng.randrange(3)),
                    }
                    for _ in range(rng.randrange(6))
                ],
            }
            fights.append((self.add_fight(**fight).pk, fight))

        def day(fight):
            return f"{fight['start_at']:%Y-%m-%d}"

        def system(fight, value):
            return fight["system"] and value in (fight["system"].name.lower(), fight["system"].region_name.lower())

        def who(fight, value):
            fields = ("name", "corporation_ticker", "alliance_ticker")
            return any(value == pilot[field].lower() for pilot in fight["pilots"] for field in fields)

        def uploader(fight, value):
            return any(value in (user.username, f"{user.username} prime") for user in fight["uploaders"])

        def text(fight, value):
            value = value.lstrip("#")
            value = value.lower()
            tagged = value in [tag.name for tag in fight["tags"]]
            return tagged or value in fight["title"].lower() or value in fight["notes"].lower()

        filters = {
            "date_from": (["2026-10-02", "2026-10-03"], lambda fight, value: day(fight) >= value),
            "date_to": (["2026-10-02", "2026-10-03"], lambda fight, value: day(fight) <= value),
            "system": (["jita", "the forge"], system),
            "who": (["ann", "abc", "def", "nobody"], who),
            "ship": (["loki", "sabre"], lambda fight, value: any(value.title() in p["flew"] for p in fight["pilots"])),
            "uploader": (["anna", "boris prime"], uploader),
            "text": (["home", "#LOST", "Raw"], text),
            "min_pilots": (
                [0, 1, 3],
                lambda fight, value: [p["kind"] for p in fight["pilots"]].count("pilot") >= value,
            ),
            "ours": (
                [True],
                lambda fight, value: any(p["is_aa_member"] or p["on"] == "We" for p in fight["pilots"]),
            ),
        }
        found = 0
        for number in range(len(filters) + 1):
            for names in combinations(filters, number):
                query = {name: rng.choice(filters[name][0]) for name in names}
                expected = [
                    pk
                    for pk, fight in fights
                    if not fight["deleted_at"] and all(filters[name][1](fight, query[name]) for name in names)
                ]
                found += bool(expected)
                with self.subTest(query):
                    self.assertEqual(self.search(**query), expected)
        self.assertGreater(found, 200)

    def test_our_side_is_everyone_on_the_friendly_side_and_every_member(self):
        fights = [
            self.add_fight(pilots).pk
            for pilots in (
                [{"on": "We"}, {"on": "They"}],  # allies without anybody who is registered here
                [{"on": "They", "is_aa_member": True}],  # a curator moved him there
                [{"on": "They"}, {}],
                [],
            )
        ]
        self.assertEqual(self.search(ours=True), fights[:2])
        self.assertEqual(self.search(), fights)

    def test_minimum_size_counts_every_pilot_of_the_fight(self):
        """Not only those that another filter looks for."""
        fight = self.add_fight([{"corporation_ticker": "ABC", "flew": ["Loki"]}, {"flew": ["Sabre"]}, {}])
        for query in ({"who": "abc"}, {"who": "Pilot 1"}, {"ship": "Loki"}):
            self.assertEqual(self.search(min_pilots=3, **query), [fight.pk], query)
            self.assertEqual(self.search(min_pilots=4, **query), [], query)

    def test_a_search_takes_a_few_queries_without_rows_to_throw_away(self):
        self.client.force_login(self.users["anna"])
        pilot = {"corporation_ticker": "ABC", "is_aa_member": True, "flew": ["Loki", "Loki"]}
        query = {
            "date_from": "2026-10-01",
            "date_to": "2026-10-01",
            "system": "Jita",
            "who": "ABC",
            "ship": "Loki",
            "uploader": "anna",
            "text": "home",
            "min_pilots": 2,
            "ours": "on",
        }
        self.client.get(reverse("fightlog:index"))  # fills Alliance Auth's caches
        counts = []
        for number in (1, 2, 3):
            self.add_fight([pilot] * 3, self.users.values(), self.tags, system=self.systems[0])
            with CaptureQueriesContext(connection) as queries:
                page = self.client.get(reverse("fightlog:index"), query)
            self.assertEqual(len(page.context["page"]), number)
            counts.append(len(queries))
            searches = [q["sql"] for q in queries if re.search(r"FROM .fightlog_fight\W", q["sql"])]
            self.assertEqual(len(searches), 2)  # the number of fights, and the page
            for sql in searches:
                self.assertNotIn("DISTINCT", sql)
                joined = re.findall(r"JOIN \W(\w+)", sql.partition(" WHERE ")[0])
                self.assertLessEqual(set(joined), {"fightlog_solarsystem", "auth_user"})
        self.assertEqual(len(set(counts)), 1, counts)

    def test_organisations_that_only_the_log_names(self):
        """Without an answer from ESI a pilot has a ticker and no ID."""
        now = timezone.now()
        Corporation.objects.create(id=1, name="Alpha Works", ticker="SAME", fetched_at=now)
        Corporation.objects.create(id=2, name="Nameless", ticker="", fetched_at=now)
        Alliance.objects.create(id=3, name="Alpha Pact", ticker="SAME", fetched_at=now)
        Alliance.objects.create(id=4, name="Both", ticker="ONE", fetched_at=now)
        Corporation.objects.create(id=5, name="Both", ticker="TWO", fetched_at=now)
        corp, alliance = (
            self.add_fight([{}, {field: "SAME"}]).pk for field in ("corporation_ticker", "alliance_ticker")
        )
        self.add_fight([{"corporation_id": 9, "corporation_ticker": "SAME"}])  # had the ticker at another time
        both = [self.add_fight([pilot]).pk for pilot in ({"alliance_id": 4}, {"corporation_id": 5})]
        self.assertEqual(self.search(who="alpha works"), [corp])
        self.assertEqual(self.search(who="alpha pact"), [alliance])
        self.assertEqual(self.search(who="nameless"), [])
        self.assertEqual(self.search(who="both"), both)


class MyLogsTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_user("member", [(100, "Listener")])
        cls.other = make_user("other")
        cls.url = reverse("fightlog:my_logs")

    def setUp(self):
        self.client.force_login(self.user)

    def add_logs(self, count, uploaders=None, first=1):
        """The first is the newest."""
        start = datetime(2026, 10, 1, tzinfo=dt_timezone.utc)
        logs = CombatLog.objects.bulk_create(
            CombatLog(
                listener_name=f"Pilot {n}", session_started_at=start - timedelta(hours=n), sha256=str(n), raw_gz=b""
            )
            for n in range(first, first + count)
        )
        uploads = [CombatLogUpload(log=log, user=user) for log in logs for user in uploaders or [self.user]]
        CombatLogUpload.objects.bulk_create(uploads)
        return logs

    def names(self, response):
        return re.findall(r"<td>(Pilot \d+)</td>", response.content.decode())

    def test_every_log_is_on_one_of_the_pages(self):
        self.add_logs(510)
        page = self.client.get(self.url)
        seen = self.names(page)
        while older := re.search(r'href="(\?[^"]*)">Older', page.content.decode()):
            page = self.client.get(self.url + older[1])
            self.assertLessEqual(len(self.names(page)), 50)
            seen += self.names(page)
        self.assertEqual(seen, [f"Pilot {n}" for n in range(1, 511)])
        self.assertContains(page, "510 logs")

    def test_the_number_of_queries_does_not_depend_on_the_number_of_logs(self):
        times = [datetime(2026, 10, day, tzinfo=dt_timezone.utc) for day in (1, 2)]
        fights = [Fight.objects.create(title=f"Fight {t.day}", start_at=t, end_at=t) for t in times]
        self.client.get(self.url)  # fills Alliance Auth's caches
        counts = []
        for first, total in ((1, 1), (2, 30)):
            Engagement.objects.bulk_create(
                Engagement(log=log, fight=fight, start_at=times[0], end_at=times[1], store=b"")
                for log in self.add_logs(total + 1 - first, first=first)
                for fight in [None, *fights, *fights]
            )
            with CaptureQueriesContext(connection) as queries:
                page = self.client.get(self.url)
            counts.append(len(queries))
            self.assertNotRegex(" ".join(q["sql"] for q in queries), r"\bstore\b|raw_gz")
            links = re.findall(r">(Fight \d)</a>", page.content.decode())
            self.assertEqual(links, ["Fight 2", "Fight 1"] * total)
        self.assertEqual(counts[0], counts[1])

    def test_logs_of_others_are_left_out_and_shared_ones_shown_once(self):
        shared, uploaded, listened, _ = self.add_logs(4, uploaders=[self.other])
        for log in (shared, uploaded):
            log.uploads.create(user=self.user)
        CombatLog.objects.filter(pk__in=[shared.pk, listened.pk]).update(listener_character_id=100)
        page = self.client.get(self.url)
        self.assertEqual(self.names(page), ["Pilot 1", "Pilot 2", "Pilot 3"])

    def test_deleting_a_log_returns_to_the_page_it_was_on(self):
        def delete_first(page):
            action = r'<form method="post" action="([^"]*/delete/)">(.*?)</form>'
            url, form = re.search(action, page.content.decode(), re.S).groups()
            return self.client.post(url, dict(re.findall(r'name="(\w+)" value="([^"]*)"', form)), follow=True)

        self.add_logs(102)
        page = delete_first(self.client.get(self.url, {"page": 3}))
        self.assertEqual(self.names(page), ["Pilot 102"])
        page = delete_first(page)  # the last one there: page 3 is gone
        self.assertEqual(self.names(page), [f"Pilot {n}" for n in range(51, 101)])


class ApiTest(ViewTestCase):
    def test_no_run_of_the_tests_sees_results_cached_by_another(self):
        """Every run gives its fights the same IDs, which cached results are found by."""
        self.assertEqual(len(cache.key_prefix), 32)

    def test_analysis(self):
        self.login(self.member)
        url = reverse("fightlog:api_analysis", args=[self.fight.pk])
        data = self.client.get(url).json()
        self.assertTrue(data["built"])
        self.assertTrue(data["pilots"])
        self.assertTrue(data["series"]["damage_out"])
        log_ids = ",".join(str(i) for i in data["active_logs"][:1])
        one = self.client.get(
            url, {"logs": log_ids + ",x,99999", "bucket": "7", "non_ships": "1", "perspective": "pilot:p:Pilot 001"}
        ).json()
        self.assertEqual(len(one["active_logs"]), 1)
        self.assertEqual(one["bucket"], 10)
        self.assertEqual(one["perspective"], "pilot:p:Pilot 001")
        self.assertEqual(self.client.get(reverse("fightlog:api_analysis", args=[999999])).status_code, 404)

    def test_events_pilot_status(self):
        self.login(self.member)
        start = int(self.fight.start_at.timestamp())
        events = self.client.get(
            reverse("fightlog:api_events", args=[self.fight.pk]),
            {"start": start, "end": start + 120, "kinds": "damage,bogus", "limit": "5"},
        ).json()
        self.assertEqual(len(events["events"]), 5)
        self.assertGreater(events["total"], 5)
        pilot = self.client.get(reverse("fightlog:api_pilot", args=[self.fight.pk]), {"key": "p:Pilot 001"}).json()
        self.assertTrue(pilot["weapons"])
        self.assertTrue(pilot["participant"]["ship_rows"])
        self.assertEqual(self.client.get(reverse("fightlog:api_pilot", args=[self.fight.pk])).status_code, 404)
        status = self.client.get(reverse("fightlog:api_fight_status", args=[self.fight.pk])).json()
        self.assertTrue(status["built"])

    def test_time_window(self):
        self.login(self.member)
        url = reverse("fightlog:api_analysis", args=[self.fight.pk])
        whole = self.client.get(url).json()
        lo, hi = whole["start"] + 120, whole["start"] + 299
        zoomed = self.client.get(url, {"from": lo, "to": hi}).json()
        self.assertEqual(zoomed["window"], [lo, hi])
        self.assertTrue(lo <= zoomed["start"] <= zoomed["end"] <= hi)
        self.assertLess(sum(zoomed["series"]["damage_out"]), sum(whole["series"]["damage_out"]))
        # Every 10 s bucket the window touches, quiet ones included.
        self.assertEqual(zoomed["labels"], list(range(lo // 10 * 10, hi // 10 * 10 + 10, 10)))
        for bad in ({"from": hi, "to": lo}, {"from": lo}, {"from": "x", "to": hi}, {"from": 0, "to": 10**7}):
            self.assertIsNone(self.client.get(url, bad).json()["window"], bad)
        # Events are clipped to the window; the pilot drill-down follows it too.
        events = self.client.get(
            reverse("fightlog:api_events", args=[self.fight.pk]),
            {"start": 0, "end": 2**31 - 1, "from": lo, "to": hi, "limit": "1000"},
        ).json()
        self.assertTrue(events["events"])
        self.assertTrue(all(lo <= e["t"] <= hi for e in events["events"]))
        row = max(zoomed["pilots"], key=lambda r: r["damage_out"])
        pilot = self.client.get(
            reverse("fightlog:api_pilot", args=[self.fight.pk]), {"key": row["key"], "from": lo, "to": hi}
        ).json()
        self.assertEqual(sum(w["damage"] for w in pilot["weapons"]), row["damage_out"])

    def test_events_behind_a_point_of_the_chart(self):
        """From a pilot, a log or a side: the list of a bucket adds up to what the chart counts in it."""
        self.login(self.member)

        def get(name, **query):
            return self.client.get(reverse(f"fightlog:{name}", args=[self.fight.pk]), query).json()

        lines = ("damage_out", "damage_in", "friendly_fire", "missile_out")
        log = CombatLog.objects.get(listener_name="Pilot 006")
        ours, theirs = self.fight.sides.order_by("order").values_list("pk", flat=True)[:2]
        sides = {p.name: p.side_id for p in self.fight.participants.all()}
        for perspective, seen_from in (
            ("pilot:p:Pilot 001", ["Pilot 001"]),
            (f"log:{log.pk}", ["Pilot 006"]),
            (f"side:{theirs}", [name for name, side in sides.items() if side == theirs]),
        ):
            with self.subTest(perspective=perspective):
                # The list has the hits on drones too.
                chart = get("api_analysis", perspective=perspective, non_ships="1")
                counted = [sum(values) for values in zip(*(chart["series"][name] for name in lines))]
                bucket = counted.index(max(counted))
                t = chart["labels"][bucket]
                events = get("api_events", perspective=perspective, start=t, end=t + 9, limit="1000")
                damage = [e for e in events["events"] if e["kind"] == "damage"]
                self.assertEqual(sum(e["amount"] for e in damage), counted[bucket])
                self.assertGreater(counted[bucket], 0)
                self.assertEqual([e for e in events["events"] if not {e["src"], e["tgt"]} & set(seen_from)], [])
                if perspective.startswith("log:"):
                    self.assertEqual({e["log"] for e in events["events"]}, {"Pilot 006"})
                everyone = get("api_events", perspective=f"side:{ours}", start=t, end=t + 9, limit="1")
                self.assertLess(events["total"], everyone["total"])
                # A pilot's own list holds all of that pilot, whatever the page is seen from.
                self.assertEqual(
                    get("api_events", key="p:Pilot 001", perspective=perspective, limit="1000"),
                    get("api_events", key="p:Pilot 001", limit="1000"),
                )


class UploadApiTest(ViewTestCase):
    def test_upload_flow(self):
        self.login(self.owner)
        url = reverse("fightlog:api_upload")
        self.assertEqual(self.client.post(url).status_code, 400)
        name = FIVE_LOGS[2]
        with self.captureOnCommitCallbacks(execute=False), offline():
            response = self.client.post(url, {"file": SimpleUploadedFile(fixture_filename(name), fixture_bytes(name))})
        self.assertEqual(response.status_code, 200)
        log_id = response.json()["log_id"]
        status = self.client.get(reverse("fightlog:api_log", args=[log_id])).json()
        self.assertEqual(status["status"], "pending")
        self.login(self.member)
        rejected = self.client.post(url, {"file": SimpleUploadedFile(fixture_filename(name), fixture_bytes(name))})
        self.assertEqual(rejected.status_code, 422)
        with mock.patch("fightlog.app_settings.FIGHTLOG_MAX_UPLOAD_MB", 0):
            big = self.client.post(url, {"file": SimpleUploadedFile("x.txt", b"abc")})
        self.assertEqual(big.status_code, 413)
        self.assertEqual(self.client.get(reverse("fightlog:api_log", args=[999999])).status_code, 404)

    def test_a_failed_log_can_be_uploaded_again(self):
        self.login(self.owner)

        def upload():
            file = SimpleUploadedFile(fixture_filename(FIVE_LOGS[2]), fixture_bytes(FIVE_LOGS[2]))
            with self.captureOnCommitCallbacks(execute=True), offline():
                sent = self.client.post(reverse("fightlog:api_upload"), {"file": file}).json()
            return sent, self.client.get(reverse("fightlog:api_log", args=[sent["log_id"]])).json()

        error = RuntimeError("table fightlog_engagement is full")
        with (
            mock.patch("fightlog.services.ingest._store_parsed", side_effect=error),
            self.assertLogs("extensions.fightlog", "ERROR") as logs,
        ):
            _, log = upload()
        self.assertIn(str(error), "".join(logs.output))
        self.assertEqual(log["status"], "failed")
        self.assertIn("Upload the log again", log["message"])
        self.assertNotIn("table", log["message"])
        notification = self.owner.notification_set.get()
        self.assertIn("Upload the log again", notification.message)
        self.assertNotIn("table", notification.message)
        sent, log = upload()
        self.assertEqual(sent["status"], "requeued")
        self.assertIn("back in the queue", sent["message"])
        self.assertEqual((log["status"], log["message"]), ("parsed", ""))
        self.assertTrue(log["fights"][0]["built"])
        sent, _ = upload()
        self.assertEqual((sent["status"], sent["message"]), ("duplicate", "You already uploaded this log."))

    def test_status_of_several_logs(self):
        url = reverse("fightlog:api_logs")
        self.assertEqual(self.client.get(url).status_code, 302)
        self.login(self.outsider)
        self.assertNotEqual(self.client.get(url).status_code, 200)
        first, second = CombatLog.objects.order_by("pk")
        with self.captureOnCommitCallbacks(execute=False):
            deletion.delete_fight(self.fight, self.curator)
        self.login(self.member)  # not one of this user's logs
        self.assertEqual(self.client.get(url, {"ids": f"{second.pk},{first.pk}"}).json(), {"logs": []})
        self.assertEqual(self.client.get(reverse("fightlog:api_log", args=[first.pk])).status_code, 404)
        for user in (self.owner, self.curator):
            self.login(user)
            logs = self.client.get(url, {"ids": f"{second.pk},{first.pk}"}).json()["logs"]
            single = [self.client.get(reverse("fightlog:api_log", args=[pk])).json() for pk in (first.pk, second.pk)]
            self.assertEqual(sorted(logs, key=lambda log: log["id"]), single)
            deleted = next(fight for fight in single[0]["fights"] if fight["deleted"])
            self.assertEqual("url" in deleted, user == self.curator)  # what the page shows depends on who asks
        self.assertEqual(self.client.post(url).status_code, 405)

    def test_status_of_logs_with_bad_ids(self):
        self.login(self.owner)
        first, second = CombatLog.objects.order_by("pk")

        def ids(value):
            return [log["id"] for log in self.client.get(reverse("fightlog:api_logs"), value).json()["logs"]]

        self.assertEqual(ids({}), [])
        self.assertEqual(ids({"ids": ""}), [])
        self.assertEqual(
            ids({"ids": f"x,,-1,1.5,\u00b2,999999,{'9' * 19},{'9' * 5000},{second.pk},{second.pk}"}), [second.pk]
        )
        with mock.patch("fightlog.views.upload.MAX_STATUS_LOGS", 2):
            # The same log twice is one log, but one that is gone counts.
            self.assertCountEqual(ids({"ids": f"{first.pk},{first.pk},{second.pk}"}), [first.pk, second.pk])
            self.assertEqual(ids({"ids": f"999999,{first.pk},{second.pk}"}), [first.pk])

    def test_many_logs_take_as_many_queries_as_one(self):
        self.login(self.member)
        logs = [
            CombatLog.objects.create(listener_name="x", sha256=str(n), raw_gz=b"", status="parsed") for n in range(9)
        ]
        span = {"start_at": self.fight.start_at, "end_at": self.fight.end_at}
        CombatLogUpload.objects.bulk_create(CombatLogUpload(log=log, user=self.member) for log in logs)
        for log in logs * 2:  # two stretches in the same fight
            Engagement.objects.create(log=log, fight=self.fight, store=b"", **span)

        def ask(some):
            with CaptureQueriesContext(connection) as queries:
                answer = self.client.get(
                    reverse("fightlog:api_logs"), {"ids": ",".join(str(log.pk) for log in some)}
                ).json()
            self.assertEqual(
                [[f["id"] for f in log["fights"]] for log in answer["logs"]], [[self.fight.pk]] * len(some)
            )
            return [query["sql"] for query in queries if "SELECT" in query["sql"] and "fightlog_" in query["sql"]]

        self.assertEqual(len(ask(logs[:1])), 2)
        many = ask(logs)
        self.assertEqual(len(many), 2)
        for column in ("raw_gz", "store", "summary", "warnings", "context"):
            self.assertNotIn(f'"{column}"', "".join(many))

    def test_delete_rights(self):
        log = CombatLog.objects.filter(listener_name="Pilot 006").first()
        self.login(self.member)
        self.assertEqual(self.client.delete(reverse("fightlog:api_log", args=[log.pk])).status_code, 403)
        response = self.client.post(reverse("fightlog:delete_log", args=[log.pk]), {"next": "https://evil.example/"})
        self.assertRedirects(response, reverse("fightlog:my_logs"), fetch_redirect_response=False)
        self.assertTrue(CombatLog.objects.filter(pk=log.pk).exists())
        self.login(self.owner)
        with self.captureOnCommitCallbacks(execute=False):
            response = self.client.post(
                reverse("fightlog:delete_log", args=[log.pk]), {"next": reverse("fightlog:index")}
            )
        self.assertRedirects(response, reverse("fightlog:index"), fetch_redirect_response=False)
        self.assertFalse(CombatLog.objects.filter(pk=log.pk).exists())
        other = CombatLog.objects.first()
        with self.captureOnCommitCallbacks(execute=False):
            self.assertEqual(
                self.client.delete(reverse("fightlog:api_log", args=[other.pk])).json()["status"], "deleted"
            )


class CurationViewTest(ViewTestCase):
    def edit(self, action, data, user=None, rebuild=False):
        self.login(user or self.owner)
        with offline(), self.captureOnCommitCallbacks(execute=rebuild):
            return self.client.post(reverse("fightlog:edit", args=[self.fight.pk, action]), data)

    def said(self, action, data, user=None, rebuild=False) -> str:
        """What the fight page says after an edit."""
        self.client.logout()  # forgets what it said before
        response = self.edit(action, data, user, rebuild)
        self.assertRedirects(response, self.fight.get_absolute_url(), fetch_redirect_response=False)
        return " ".join(str(message) for message in get_messages(response.wsgi_request))

    def page(self, user=None):
        self.login(user or self.owner)
        return self.client.get(self.fight.get_absolute_url())

    def test_member_cannot_edit(self):
        self.assertEqual(self.edit("rename", {"title": "x"}, self.member).status_code, 403)
        self.assertEqual(self.edit("bogus", {}).status_code, 403)

    def test_text_actions(self):
        self.assertEqual(self.edit("rename", {"title": "Renamed"}).status_code, 302)
        self.edit("notes", {"notes": "n"})
        self.edit("tags", {"tags": "#a, b"})
        self.edit("system", {"system": "Jita"})
        self.edit("system", {"system": "Nope"})
        fight = Fight.objects.get(pk=self.fight.pk)
        self.assertEqual((fight.title, fight.notes, fight.system.name), ("Renamed", "n", "Jita"))
        self.assertEqual(fight.tags.count(), 2)

    def test_sides_and_attribution(self):
        side = self.fight.sides.get(order=0)
        key = self.fight.participants.filter(corporation_ticker="YAGAS").first().key
        self.edit("side", {"keys": [key], "side": side.pk})
        self.edit("side", {"keys": [key], "side": "0"})
        self.edit("side_rename", {"side": side.pk, "name": "WE"})
        self.assertEqual(self.fight.sides.get(order=0).name, "WE")
        actor = self.fight.participants.filter(kind=Participant.Kind.SHIP_ONLY).first()
        self.edit("attribute", {"actor": actor.key, "pilot": "p:Pilot 006"})
        self.edit("attribute", {"actor": "p:x", "pilot": "p:y"})
        self.assertEqual(self.fight.attribution_overrides.count(), 1)

    def attribute(self, *keys: str, pilot: str) -> None:
        for key in keys:
            self.assertEqual(self.said("attribute", {"actor": key, "pilot": pilot}), "")
        with offline():
            rebuild_fight(self.fight.pk)

    def ship_only(self) -> dict[str, str | None]:
        actors = self.fight.participants.filter(kind=Participant.Kind.SHIP_ONLY)
        return dict(actors.values_list("key", "attributed_to__name"))

    def test_attributions_can_be_undone(self):
        before = self.ship_only()
        keys = [key for key, pilot in before.items() if pilot is None]
        self.attribute(*keys, pilot="p:Pilot 006")
        # Where another log shows the same event too, the event itself gets the name, and then no actor is left.
        self.assertEqual({self.ship_only().get(key, "gone") for key in keys}, {"Pilot 006", "gone"})
        page = self.page()
        self.assertNotContains(page, "Unattributed actors")
        self.assertContains(page, "Attributed by hand", count=1)
        self.assertNotContains(page, "no effect now")
        for key in keys:
            self.assertContains(page, f'<input type="hidden" name="actor" value="{key}">', html=True)
            self.assertContains(page, f"Unknown {key.split(':', 3)[3]} → Pilot 006")
        self.assertNotContains(self.page(self.member), 'name="actor"')

        self.attribute(*keys, pilot="auto")
        self.assertEqual(self.ship_only(), before)
        self.assertFalse(self.fight.attribution_overrides.exists())
        self.assertNotContains(self.page(), "Attributed by hand")
        change = self.fight.changes.first()
        self.assertEqual((change.action, change.user), (FightChange.Action.ATTRIBUTE, self.owner))
        self.assertEqual(change.details, {"actor": keys[-1], "pilot": "automatic"})
        for nothing in (keys[0], "p:x"):
            self.assertEqual(self.said("attribute", {"actor": nothing, "pilot": "auto"}), "Nothing to undo.")
        self.assertEqual(self.fight.changes.count(), 2 * len(keys))

    def test_nobody_is_offered_both_a_choice_and_its_undo(self):
        key = next(key for key, pilot in self.ship_only().items() if pilot is None)
        self.edit("attribute", {"actor": key, "pilot": "p:Pilot 006"})  # not rebuilt yet
        page = self.page()
        self.assertContains(page, f'<input type="hidden" name="actor" value="{key}">', count=1, html=True)
        self.assertEqual([row["key"] for row in page.context["manual_attributions"]], [key])

    def test_an_attribution_without_effect_can_be_undone_too(self):
        """Its pilot or its log has left the fight. It would count again when they come back."""
        key = next(key for key, pilot in self.ship_only().items() if pilot is None)
        self.attribute(key, pilot="p:Gone Pilot")
        gone = CombatLog.objects.create(listener_name="Gone", sha256="gone", raw_gz=b"")
        self.attribute(f"s:{gone.pk}:friendly_act:Avatar", pilot="p:Pilot 006")
        page = self.page()
        self.assertContains(page, " → Gone Pilot")
        self.assertContains(page, "Unknown Avatar → Pilot 006")
        self.assertContains(page, "no effect now", count=2)
        self.assertIn(key, [p.key for p in page.context["unknown_actors"]])  # somebody else can be chosen
        self.attribute(key, f"s:{gone.pk}:friendly_act:Avatar", pilot="auto")
        self.assertFalse(self.fight.attribution_overrides.exists())

    def system(self) -> tuple[str | None, str]:
        fight = Fight.objects.select_related("system").get(pk=self.fight.pk)
        return fight.system.name if fight.system else None, fight.system_source

    def test_an_empty_system_field_brings_back_the_one_from_zkillboard(self):
        with offline(zkb=True):
            zkb.link_fight(self.fight)
        found = self.system()
        self.assertEqual(found[1], "zkb")
        self.edit("system", {"system": "Jita"})
        self.assertEqual(self.system(), ("Jita", "manual"))
        with (
            mock.patch.object(zkb, "zkb_get", side_effect=AssertionError("It is known already")),
            mock.patch("fightlog.tasks.queue_check") as check,
        ):
            self.assertIn("no longer set by hand", self.said("system", {"system": " "}, rebuild=True))
        check.assert_not_called()
        self.assertEqual(self.system(), found)
        self.fight.refresh_from_db()
        self.assertTrue(self.fight.is_built)
        self.assertIn(found[0], self.fight.title)
        change = self.fight.changes.first()
        self.assertEqual((change.action, change.details), (FightChange.Action.SYSTEM, {"system": "automatic"}))

    def test_an_empty_system_field_brings_back_the_one_from_the_logs(self):
        found = self.system()
        self.assertNotEqual(found[1], "zkb")
        self.edit("system", {"system": "Jita"})
        self.edit("system", {"system": ""}, rebuild=True)
        self.assertEqual(self.system(), found)
        # The first check on zKillboard comes later, and then counts.
        with offline(zkb=True):
            zkb.link_fight(self.fight)
        self.assertEqual(self.system()[1], "zkb")

    def test_an_empty_system_field_changes_nothing_when_nobody_set_one(self):
        for has_kills in (False, True):
            if has_kills:
                with offline(zkb=True):
                    zkb.link_fight(self.fight)
            before = Fight.objects.values().get(pk=self.fight.pk)
            self.assertEqual(self.said("system", {"system": ""}), "The system is already found automatically.")
            self.assertEqual(Fight.objects.values().get(pk=self.fight.pk), before)
        self.assertFalse(self.fight.changes.exists())
        self.assertEqual(self.said("system", {"system": "Jitta"}), "No solar system with that name.")
        self.assertContains(self.page(), "Leave it empty")

    def test_logs_split_merge_move(self):
        log = CombatLog.objects.filter(listener_name="Pilot 006").first()
        self.edit("exclude", {"log": log.pk, "reason": "bad"})
        self.assertEqual(self.fight.log_exclusions.get().log, log)
        self.edit("include", {"log": log.pk})
        self.assertFalse(self.fight.log_exclusions.exists())
        self.edit("split", {"at": "not a time"})
        mid = self.fight.start_at + (self.fight.end_at - self.fight.start_at) / 2
        self.edit("split", {"at": mid.strftime("%Y-%m-%d %H:%M:%S")})
        self.assertEqual(Fight.objects.filter(start_at__gte=mid).count() >= 1, True)
        other = Fight.objects.exclude(pk=self.fight.pk).order_by("-pk").first()
        engagement = self.fight.engagements.first()
        self.edit("move", {"engagement": engagement.pk, "target": other.pk})
        self.assertEqual(Fight.objects.get(pk=other.pk).engagements.filter(pk=engagement.pk).count(), 1)
        stranger_fight = Fight.objects.create(title="s", start_at=self.fight.start_at, end_at=self.fight.end_at)
        self.assertIn("edit rights on both fights", self.said("merge", {"other": stranger_fight.pk}, self.owner))
        self.assertTrue(Fight.objects.filter(pk=stranger_fight.pk).exists())
        response = self.edit("merge", {"other": other.pk})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Fight.objects.filter(pk__in=[self.fight.pk, other.pk]).count(), 1)

    def a_fight(self, title: str) -> Fight:
        """A fight 20 hours earlier: near enough, but no list has it."""
        start = self.fight.start_at - timedelta(hours=20)
        return Fight.objects.create(title=title, start_at=start, end_at=start + timedelta(minutes=5))

    def test_a_fight_number_wins_over_the_list(self):
        listed, filled_in = self.a_fight("listed"), self.a_fight("filled in")
        engagement = self.fight.engagements.first()
        self.edit("move", {"engagement": engagement.pk, "target": listed.pk, "number": filled_in.pk}, self.curator)
        engagement.refresh_from_db()
        self.assertEqual(engagement.fight, filled_in)
        self.edit("merge", {"other": listed.pk, "number": f" #{filled_in.pk} "}, self.curator)
        self.assertEqual(set(Fight.objects.filter(pk__in=[listed.pk, filled_in.pk])), {listed})
        engagement.refresh_from_db()
        self.assertEqual(engagement.fight, self.fight)

    def test_the_number_of_a_fight_that_was_merged_away(self):
        target = self.a_fight("target")
        FightRedirect.objects.create(old_id=424242, fight=target)
        engagement = self.fight.engagements.first()
        self.edit("move", {"engagement": engagement.pk, "number": "424242"}, self.curator)
        engagement.refresh_from_db()
        self.assertEqual(engagement.fight, target)
        FightRedirect.objects.update(fight=self.fight)
        self.assertIn("#424242 is this fight", self.said("merge", {"number": "424242"}, self.curator))

    def test_a_fight_number_that_cannot_be(self):
        strange, deleted = self.a_fight("strange"), self.a_fight("deleted")
        Fight.objects.filter(pk=deleted.pk).update(deleted_at=deleted.start_at)
        engagement = self.fight.engagements.first()
        month_ago = self.a_fight("month ago")
        then = month_ago.start_at - timedelta(days=30)
        Fight.objects.filter(pk=month_ago.pk).update(start_at=then, end_at=then)
        fights = list(Fight.objects.order_by("pk").values())
        for number, user, message in (
            (month_ago.pk, self.curator, f"Fight #{month_ago.pk} was on {then:%Y-%m-%d}. That is more than a day away"),
            ("999999", self.owner, "There is no fight #999999."),
            ("99999999999999999999", self.owner, "There is no fight #99999999999999999999."),
            ("skirmish", self.owner, "“skirmish” is not a fight number."),
            ("", self.owner, "Pick a fight or fill in its number."),
            (self.fight.pk, self.owner, f"#{self.fight.pk} is this fight."),
            (strange.pk, self.owner, f"you can't edit fight #{strange.pk}"),
            (deleted.pk, self.owner, f"There is no fight #{deleted.pk}."),
            (deleted.pk, self.curator, f"Fight #{deleted.pk} is deleted."),
        ):
            for action, listed in (("merge", "other"), ("move", "target")):
                for field in ("number", listed):
                    with self.subTest(message, action=action, field=field):
                        data = {"engagement": engagement.pk, field: number}
                        self.assertIn(message, self.said(action, data, user))
        self.assertEqual(list(Fight.objects.order_by("pk").values()), fights)
        self.assertFalse(FightChange.objects.exists())


class DiscordAndAlliesTest(ViewTestCase):
    def test_post_to_discord(self):
        webhook = DiscordWebhook.objects.create(name="ops", url="https://discord.invalid/1")
        self.login(self.member)
        url = reverse("fightlog:discord", args=[self.fight.pk])
        self.client.post(url, {"webhook": webhook.pk})
        self.assertEqual(DiscordPost.objects.count(), 0)
        self.login(self.curator)
        detail = self.client.get(reverse("fightlog:fight", args=[self.fight.pk]))
        self.assertContains(detail, "Post to Discord")
        with mock.patch("fightlog.tasks.post_fight_to_discord.apply_async") as send:
            response = self.client.post(url, {"webhook": webhook.pk})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(DiscordPost.objects.count(), 1)
        send.assert_called_once()
        self.assertFalse(Fight.objects.get(pk=self.fight.pk).is_curated)

    def test_allies_page(self):
        self.login(self.curator)
        url = reverse("fightlog:friendlies")
        self.assertEqual(self.client.get(url).status_code, 200)
        with FakeEsi().patched():
            self.client.post(url, {"entity_type": "corporation", "identifier": "Baba Yagas"})
            self.client.post(url, {"entity_type": "alliance", "identifier": "99011699"})
            self.client.post(url, {"entity_type": "alliance", "identifier": "No Such Alliance"})
        self.assertEqual(sorted(FriendlyEntity.objects.values_list("ticker", flat=True)), ["WEFEW", "YAGAS"])
        entity = FriendlyEntity.objects.first()
        self.client.post(url, {"delete": entity.pk})
        self.assertEqual(FriendlyEntity.objects.count(), 1)


__all__ = ["curation", "json"]
