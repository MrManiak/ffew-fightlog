"""Browser tests: the fight page's JavaScript on the reference fight, in headless Chromium against a live server.

Skipped when Playwright isn't installed. To run them:

    pip install playwright && playwright install chromium
    python runtests.py fightlog.tests.test_browser

or `tox -e browser`, as CI does.

The pages load Bootstrap, Chart.js and DataTables from their CDNs, as Alliance Auth's bundles do.
"""

import os
import re
import threading
from unittest import mock, skipUnless
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from django.conf import settings
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse

from fightlog.models import CombatLog, Fight
from fightlog.services import zkb
from fightlog.services.analysis import clear_lru
from fightlog.services.rebuild import rebuild_fight

from .test_reference_fight import main_fight
from .utils import (
    ALL_PERMS,
    FIGHT_DAY_AFTER,
    FIVE_LOGS,
    fixture_bytes,
    fixture_filename,
    fleet_owner,
    ingest_fixture,
    make_user,
    offline,
)

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

READY_JS = "document.getElementById('analysis-status').textContent.includes('pilots')"
SETTLED_JS = "!document.getElementById('analysis-status').textContent.startsWith('Loading')"

TOTALS_JS = """() => {
    const r = window.fightlog.lastResult();
    const tile = document.querySelector('#totals [data-total="Damage"] [title]');
    return {
        tiles: document.querySelectorAll('#totals [data-total]').length,
        caption: document.querySelector('#totals .w-100').textContent,
        title: tile ? tile.title : '',
        expected: r.series.damage_out.reduce((a, b) => a + b, 0).toLocaleString(),
    };
}"""

DEATHS_JS = """() => {
    const r = window.fightlog.lastResult();
    const d = window.fightlog.deaths();
    const last = r.labels[r.labels.length - 1] + r.bucket - 1;
    return {
        markers: d.hits.length,
        expected: r.kills.filter((k) => k.time >= r.labels[0] && k.time <= last).length,
        labelled: d.labelled,
        hovered: d.hovered,
        hits: d.hits,
    };
}"""

RESULT_JS = """() => {
    const r = window.fightlog.lastResult();
    return {window: r.window, labels: r.labels.length, damage: r.series.damage_out.reduce((a, b) => a + b, 0)};
}"""

# Where damage to missiles shows on the page, beside what the analysis says it should be.
MISSILES_JS = """() => {
    const r = window.fightlog.lastResult();
    const tile = document.querySelector('#totals [data-total="Damage to missiles"] [title]');
    const heads = (table) => Array.from(table.querySelectorAll('thead th')).map((th) => th.textContent.trim());
    const tables = Array.from(document.querySelectorAll('table.fl-pilots'));
    const column = heads(tables[0]).indexOf('Dmg to missiles');
    const cells = tables.flatMap((table) => Array.from(table.querySelectorAll('tbody tr')))
        .map((row) => Number(row.children[column].dataset.order));
    const expected = r.series.missile_out.reduce((a, b) => a + b, 0);
    const best = r.pilots.reduce((a, b) => (b.missile_out > a.missile_out ? b : a));
    return {
        expected,
        expectedText: expected.toLocaleString(),
        tile: tile ? tile.title : '',
        line: window.fightlog.chart().data.datasets.some((d) => d.label === 'Damage to missiles'),
        column,
        tablesWithColumn: tables.filter((table) => heads(table).includes('Dmg to missiles')).length,
        tables: tables.length,
        cells: cells.reduce((a, b) => a + b, 0),
        rows: r.pilots.reduce((a, p) => a + p.missile_out, 0),
        damage: r.series.damage_out.reduce((a, b) => a + b, 0),
        best: {key: best.key, text: best.missile_out.toLocaleString()},
    };
}"""

# Where damage from the own side shows on the page, beside what the analysis says it should be.
FRIENDLY_FIRE_JS = """() => {
    const r = window.fightlog.lastResult();
    const heads = (table) => Array.from(table.querySelectorAll('thead th')).map((th) => th.textContent.trim());
    const sum = (list) => list.reduce((a, b) => a + b, 0);
    const column = (selector, name) => Array.from(document.querySelectorAll(selector)).flatMap((table) =>
        Array.from(table.querySelectorAll('tbody tr')).map((row) => row.children[heads(table).indexOf(name)].textContent));
    const tile = document.querySelectorAll('#totals [data-total="Friendly fire"] [title]');
    const worst = r.pilots.filter((p) => !p.damage_in).reduce((a, b) => (b.ff_in > a.ff_in ? b : a));
    return {
        tile: Array.from(tile).map((t) => t.title),
        out: sum(r.series.ff_out).toLocaleString(),
        in: sum(r.series.ff_in).toLocaleString(),
        columns: ['FF out', 'FF in'].map((name) => column('table.fl-pilots', name)),
        expectedColumns: ['ff_out', 'ff_in'].map((name) => sum(r.pilots.map((p) => p[name]))),
        targets: column('#targets-table', 'Friendly fire'),
        expectedTargets: r.targets.map((t) => t.ff.toLocaleString()),
        worst: {key: worst.key, name: worst.name, text: worst.ff_in.toLocaleString()},
    };
}"""

# What the page shows and keeps about the logs: the ticked boxes, the analysis, the address and the browser's storage.
LOGS_JS = """() => {
    const saved = JSON.parse(localStorage.getItem(`fightlog-fight-${document.getElementById('fight-root').dataset.fightId}`));
    const params = new URLSearchParams(location.search);
    return {
        ticked: Array.from(document.querySelectorAll('.log-toggle:checked')).map((b) => Number(b.value)).sort((a, b) => a - b),
        active: window.fightlog.lastResult().active_logs,
        address: Object.fromEntries(['logs', 'logs_off', 'logs_on'].filter((n) => params.has(n)).map((n) => [n, params.get(n)])),
        saved: {list: saved.logs || null, off: saved.logsOff, on: saved.logsOn},
        damage: window.fightlog.lastResult().pilots.reduce((sum, p) => sum + p.damage_out, 0),
    };
}"""

NOTHING_SAVED = {"list": None, "off": [], "on": []}

# The chart and everything beside it that has to follow the same choice.
CHART_JS = """() => {
    const r = window.fightlog.lastResult();
    const shown = (selector) => document.querySelectorAll(selector).length;
    return {
        lines: window.fightlog.chart() ? window.fightlog.chart().data.datasets.length : null,
        labels: r.labels.length,
        window: r.window,
        rows: shown('table.fl-pilots tbody tr'),
        pilots: r.pilots.length,
        targets: shown('#targets-table tbody tr'),
        expectedTargets: Math.min(r.targets.length, 100),
        caption: document.querySelector('#totals .w-100').textContent,
    };
}"""

# Chart.js draws nothing when the tooltip has no title or body left after filtering.
TOOLTIP_QUIET_JS = """() => {
    const t = window.fightlog.chart().tooltip;
    return t.opacity === 0 || (!t.title.length && !t.body.length);
}"""

# A pilot who is in the fight only as a killmail's victim: no log saw them do or take anything.
QUIET_PILOT = "pilot:p:Pilot 083"

# The first stretch of so many buckets without a value in any line but with a death, as fractions of the plot's width.
QUIET_STRETCH_JS = """(length) => {
    const r = window.fightlog.lastResult();
    const lines = window.fightlog.chart().data.datasets.map((d) => d.data);
    for (let i = 0; i + length <= r.labels.length; i++) {
        const [first, last] = [r.labels[i], r.labels[i + length - 1] + r.bucket - 1];
        const quiet = lines.every((data) => data.slice(i, i + length).every((v) => !v));
        if (quiet && r.kills.some((k) => k.time >= first && k.time <= last)) {
            return {from: i / (r.labels.length - 1), to: (i + length - 1) / (r.labels.length - 1)};
        }
    }
    return null;
}"""

SERIES_OFF_JS = """(label) => {
    const c = window.fightlog.chart();
    const i = c.data.datasets.findIndex((d) => d.label === label);
    return i >= 0 && !c.isDatasetVisible(i);
}"""


class OneRequestAtATime(StaticLiveServerTestCase.static_handler):
    """The live server's threads share one SQLite connection, and two requests saving the session at once trip
    over each other's savepoints: the page's own fetch against Alliance Auth's notification poll, for one."""

    lock = threading.Lock()

    def __call__(self, environ, start_response):
        with self.lock:
            return super().__call__(environ, start_response)


# TestCase first: the fight is built once per class, and SQLite's in-memory test database shares its
# connection with the live server's threads, so they see it inside the class's transaction.
@skipUnless(sync_playwright, "Playwright is not installed")
class BrowserTestCase(TestCase, StaticLiveServerTestCase):
    static_handler = OneRequestAtATime

    @classmethod
    def setUpClass(cls):
        # Playwright's sync API keeps an event loop running in this thread, which Django takes for async code.
        env = mock.patch.dict(os.environ, {"DJANGO_ALLOW_ASYNC_UNSAFE": "true"})
        env.start()
        cls.addClassCleanup(env.stop)
        cls.playwright = sync_playwright().start()
        cls.addClassCleanup(cls.playwright.stop)
        cls.browser = cls.playwright.chromium.launch()
        cls.addClassCleanup(cls.browser.close)
        super().setUpClass()

    @classmethod
    def setUpTestData(cls):
        cls.user = fleet_owner(permissions=ALL_PERMS)
        with offline(zkb=True):
            ingest_fixture(cls.user, FIVE_LOGS)
            fight = main_fight()
            zkb.link_fight(fight, now=FIGHT_DAY_AFTER)
            fight.data_version += 1
            fight.save()
            rebuild_fight(fight.pk)
        cls.fight_url = reverse("fightlog:fight", args=[fight.pk])

    def setUp(self):
        self.client.force_login(self.user)
        self.js_errors = []
        self.failed_responses = []
        self.page = self.new_browser(self.client)

    def new_browser(self, client):
        """A page in a browser of its own, with nothing stored yet, logged in as the test client's user."""
        context = self.browser.new_context(viewport={"width": 1400, "height": 1000})
        self.addCleanup(context.close)
        context.add_cookies(
            [
                {
                    "name": settings.SESSION_COOKIE_NAME,
                    "value": client.cookies[settings.SESSION_COOKIE_NAME].value,
                    "url": self.live_server_url,
                }
            ]
        )
        page = context.new_page()
        page.set_default_timeout(30000)
        page.on("pageerror", lambda exc: self.js_errors.append(f"pageerror: {exc}"))
        page.on("console", lambda msg: self.js_errors.append(f"console: {msg.text}") if msg.type == "error" else None)
        page.on("response", lambda r: self.failed_responses.append(r) if r.status >= 400 else None)
        return page

    def tearDown(self):
        # The console's "Failed to load resource" doesn't say which one.
        failed = [f"HTTP {r.status} {r.url}: {r.text()[:300]}" for r in self.failed_responses]
        self.assertEqual(self.js_errors + failed, [])

    def open_fight(self):
        self.page.goto(self.live_server_url + self.fight_url)
        self.page.wait_for_function(READY_JS)

    def close_modal(self):
        # Bootstrap ignores hide() while the fade-in transition is still running.
        self.page.wait_for_timeout(600)
        self.page.keyboard.press("Escape")
        self.page.wait_for_selector("#drill-modal", state="hidden")
        # ...and removes the backdrop only after its own fade-out.
        self.page.wait_for_selector(".modal-backdrop", state="detached")

    def chart_origin(self):
        box = self.page.locator("#timeline").bounding_box()
        return box["x"], box["y"]

    def series_off(self, label: str) -> bool:
        return self.page.evaluate(SERIES_OFF_JS, label)

    def switch_series(self, label: str, on: bool):
        """Click the series in the chart's legend and wait for it to switch."""
        self.assertEqual(self.series_off(label), on)
        spot = self.page.evaluate(
            "(label) => { const c = window.fightlog.chart();"
            " const b = c.legend.legendHitBoxes[c.data.datasets.findIndex((d) => d.label === label)];"
            " return {x: b.left + b.width / 2, y: b.top + b.height / 2}; }",
            label,
        )
        # The chart moves down the page when the zoom bar appears: where it is now.
        left, top = self.chart_origin()
        self.page.mouse.click(left + spot["x"], top + spot["y"])
        # Chart.js handles the click a frame later.
        self.page.wait_for_function(f"(label) => ({SERIES_OFF_JS})(label) === {str(not on).lower()}", arg=label)

    def drag_across_chart(self, start: float, end: float, release: bool = True):
        """Drag between two fractions of the plot's width, at mid-height."""
        area = self.page.evaluate(
            "() => { const a = window.fightlog.chart().chartArea;"
            " return {left: a.left, right: a.right, top: a.top, bottom: a.bottom}; }"
        )
        left, top = self.chart_origin()
        y = top + (area["top"] + area["bottom"]) / 2
        x = [left + area["left"] + (area["right"] - area["left"]) * f for f in (start, end)]
        self.page.mouse.move(x[0], y)
        self.page.mouse.down()
        self.page.mouse.move(x[1], y, steps=8)
        if release:
            self.release_drag()

    def release_drag(self):
        self.page.mouse.up()
        self.page.wait_for_function("new URLSearchParams(location.search).has('from')")
        self.page.wait_for_function("window.fightlog.lastResult().window !== null")
        self.page.wait_for_function(READY_JS)


class FightPageTest(BrowserTestCase):
    def test_page_shows_chart_tables_and_totals(self):
        self.open_fight()
        page = self.page
        datasets = page.evaluate("() => window.fightlog.chart().data.datasets.length")
        self.assertGreaterEqual(datasets, 3)
        self.assertGreaterEqual(page.locator("table.fl-pilots").count(), 2)
        self.assertGreater(page.locator("table.fl-pilots tbody tr").count(), 50)
        self.assertGreater(page.locator("#targets-table tbody tr").count(), 0)
        totals = page.evaluate(TOTALS_JS)
        self.assertGreaterEqual(totals["tiles"], 6)
        self.assertTrue(totals["title"].endswith(totals["expected"]), totals)
        self.assertIn("whole fight", totals["caption"])

    def test_unticking_a_log_updates_the_url_and_the_analysis(self):
        self.open_fight()
        page = self.page
        boxes = page.locator(".log-toggle")
        n_logs = boxes.count()
        first_id = boxes.first.get_attribute("value")
        others = sorted(int(box.get_attribute("value")) for box in boxes.all()[1:])
        self.assertEqual(page.evaluate(LOGS_JS)["address"], {})
        with page.expect_request(lambda r: "/analysis/" in r.url) as request:
            boxes.first.uncheck()
        page.wait_for_function(f"new URLSearchParams(location.search).get('logs_off') === '{first_id}'")
        page.wait_for_function(f"document.getElementById('analysis-status').textContent.includes('{n_logs - 1} logs')")
        # The analysis is still asked for by the full list of logs.
        asked = parse_qs(urlsplit(request.value.url).query)
        self.assertEqual(sorted(int(i) for i in asked["logs"][0].split(",")), others)
        self.assertEqual(page.evaluate(LOGS_JS)["active"], others)
        boxes.first.check()
        page.wait_for_function(f"document.getElementById('analysis-status').textContent.includes('{n_logs} logs')")
        self.assertEqual(page.evaluate(LOGS_JS)["address"], {})

    def test_perspective_switch(self):
        self.open_fight()
        page = self.page
        before = page.evaluate(RESULT_JS)["damage"]
        page.select_option("#perspective", index=1)
        page.wait_for_function(f"() => ({RESULT_JS})().damage !== {before}")
        self.assertIn(f"perspective={page.input_value('#perspective')}".replace(":", "%3A"), page.url)

    def test_pilot_drill_down_adds_up_to_the_table(self):
        self.open_fight()
        page = self.page
        first_row = page.locator("table.fl-pilots tbody tr").first
        table_damage = first_row.locator("td").nth(3).inner_text()
        first_row.locator("a.fl-pilot").click()
        page.wait_for_selector("#drill-modal.show")
        page.wait_for_selector("#weapons-table tfoot")
        self.assertEqual(page.locator("#weapons-table tfoot td").nth(1).inner_text(), table_damage)

    def test_damage_to_missiles_has_its_own_tile_line_and_columns(self):
        self.open_fight()
        page = self.page
        shown = page.evaluate(MISSILES_JS)
        self.assertGreater(shown["expected"], 0)
        self.assertTrue(shown["tile"].endswith(shown["expectedText"]), shown)
        self.assertTrue(shown["line"])
        self.assertEqual(shown["tablesWithColumn"], shown["tables"])
        self.assertEqual(shown["cells"], shown["rows"])
        self.assertGreaterEqual(shown["rows"], shown["expected"])

        # The tick box counts drones and structures as damage dealt, and leaves the missiles where they are.
        self.assertEqual(page.inner_text("label[for=non-ships]"), "Count damage to drones and structures")
        page.check("#non-ships")
        page.wait_for_function(f"() => ({MISSILES_JS})().damage > {shown['damage']}")
        ticked = page.evaluate(MISSILES_JS)
        self.assertEqual((ticked["expected"], ticked["cells"]), (shown["expected"], shown["cells"]))

        # The pilot who hit the most missiles: the pop-up's Missiles column adds up to the table's cell.
        best = ticked["best"]
        row = page.locator("table.fl-pilots tbody tr", has=page.locator(f'a.fl-pilot[data-key="{best["key"]}"]'))
        self.assertEqual(row.locator("td").nth(ticked["column"]).inner_text(), best["text"])
        row.locator("a.fl-pilot").click()
        page.wait_for_selector("#weapons-table tfoot")
        heads = page.locator("#weapons-table thead th").all_inner_texts()
        self.assertIn("Missiles", heads)
        self.assertNotIn("Drones & missiles", heads)
        total = page.locator("#weapons-table tfoot td").nth(heads.index("Missiles"))
        self.assertEqual(total.inner_text(), best["text"])

    def test_damage_from_the_own_side_shows_beside_the_damage_from_others(self):
        self.open_fight()
        page = self.page
        shown = page.evaluate(FRIENDLY_FIRE_JS)
        # What a side deals to itself it also takes: one figure.
        self.assertEqual(shown["tile"], [f"Friendly fire: {shown['out']}"])
        self.assertEqual(shown["out"], shown["in"])
        columns = [sum(int(re.sub(r"\D", "", cell) or 0) for cell in cells) for cells in shown["columns"]]
        self.assertEqual(columns, shown["expectedColumns"])
        self.assertGreater(columns[1], 0)
        self.assertEqual(shown["targets"], shown["expectedTargets"])

        # A pilot whom only the own side hit is in Targets, and the pop-up says by whom.
        worst = shown["worst"]
        page.locator("#targets-table tbody tr", has_text=worst["name"]).locator("a.fl-pilot").click()
        page.wait_for_selector("#weapons-table tfoot")
        self.assertIn("Friendly fire from", page.locator("#drill-modal h6").all_inner_texts())
        self.assertNotIn("Damaged by", page.locator("#drill-modal h6").all_inner_texts())
        self.close_modal()

        # Seen from that pilot, what went out and what came in are two figures.
        page.select_option("#perspective", f"pilot:{worst['key']}")
        page.wait_for_function(
            "(text) => document.querySelector('#totals .w-100').textContent.includes(text)", arg=worst["name"]
        )
        shown = page.evaluate(FRIENDLY_FIRE_JS)
        self.assertEqual(shown["in"], worst["text"])
        self.assertEqual(shown["tile"], [f"Friendly fire out: {shown['out']}", f"Friendly fire in: {shown['in']}"])

    def test_chart_click_shows_the_events_in_that_bucket(self):
        self.open_fight()
        page = self.page
        busiest_x = page.evaluate(
            "() => { const c = window.fightlog.chart();"
            " const sums = c.data.labels.map((_, i) => c.data.datasets.reduce((s, d) => s + (d.data[i] || 0), 0));"
            " return c.scales.x.getPixelForValue(sums.indexOf(Math.max(...sums))); }"
        )
        box = page.locator("#timeline").bounding_box()
        page.mouse.click(box["x"] + busiest_x, box["y"] + box["height"] * 0.5)
        page.wait_for_function("document.getElementById('drill-title').textContent.startsWith('Events')")
        self.assertGreater(page.locator("#events-table tbody tr").count(), 0)

    def test_death_markers(self):
        self.open_fight()
        page = self.page
        deaths = page.evaluate(DEATHS_JS)
        self.assertGreater(deaths["expected"], 10)
        self.assertEqual(deaths["markers"], deaths["expected"])
        # No ship names in the whole-fight view.
        self.assertEqual(deaths["labelled"], 0)
        self.assertTrue(page.is_visible("#death-legend"))

        # Hovering one shows who lost what, instead of the series tooltip.
        left, top = self.chart_origin()
        spot = deaths["hits"][len(deaths["hits"]) // 2]
        page.mouse.move(left + spot["x"], top + spot["y"])
        page.wait_for_selector(".fightlog-death-tip", state="visible")
        tip = page.inner_text(".fightlog-death-tip")
        self.assertIn(" lost ", tip)
        self.assertIn("zKillboard", tip)
        self.assertIsNotNone(page.evaluate(DEATHS_JS)["hovered"])
        page.wait_for_function(TOOLTIP_QUIET_JS)

        # Clicking it opens the killmail, not the bucket's events.
        page.evaluate(
            "() => { window.__opened = []; window.open = (url) => { window.__opened.push(url); return null; }; }"
        )
        page.mouse.click(left + spot["x"], top + spot["y"])
        page.wait_for_function("() => window.__opened.length > 0")
        self.assertTrue(page.evaluate("() => window.__opened[0]").startswith("https://zkillboard.com/kill/"))
        page.wait_for_timeout(600)
        self.assertEqual(page.locator("#drill-modal.show").count(), 0)

    def test_dragging_across_the_chart_zooms_the_page(self):
        self.open_fight()
        page = self.page
        full = page.evaluate(RESULT_JS)

        # The selection is drawn while dragging, without the series tooltip over it.
        self.drag_across_chart(0.55, 0.8, release=False)
        band = page.locator(".fightlog-zoom-box")
        self.assertTrue(band.is_visible())
        self.assertIn("–", band.inner_text())
        self.assertGreater(band.bounding_box()["width"], 100)
        page.wait_for_function(TOOLTIP_QUIET_JS)
        self.release_drag()

        zoomed = page.evaluate(RESULT_JS)
        self.assertTrue(zoomed["window"])
        self.assertLess(zoomed["labels"], full["labels"])
        self.assertTrue(0 < zoomed["damage"] < full["damage"], (zoomed, full))
        self.assertTrue(page.is_visible("#zoom-bar"))
        # The click that ends the drag doesn't open the bucket's events.
        page.wait_for_timeout(600)
        self.assertEqual(page.locator("#drill-modal.show").count(), 0)

        # The totals, the death markers and the pilot drill-down follow the window.
        totals = page.evaluate(TOTALS_JS)
        self.assertTrue(totals["title"].endswith(totals["expected"]), totals)
        self.assertNotIn("whole fight", totals["caption"])
        deaths = page.evaluate(DEATHS_JS)
        self.assertGreater(deaths["markers"], 0)
        self.assertEqual(deaths["markers"], deaths["expected"])
        self.assertGreater(deaths["labelled"], 0)
        first_row = page.locator("table.fl-pilots tbody tr").first
        table_damage = first_row.locator("td").nth(3).inner_text()
        first_row.locator("a.fl-pilot").click()
        page.wait_for_selector("#weapons-table tfoot")
        self.assertEqual(page.locator("#weapons-table tfoot td").nth(1).inner_text(), table_damage)
        self.close_modal()

        page.click("#zoom-reset")
        page.wait_for_function("!new URLSearchParams(location.search).has('from')")
        page.wait_for_function(f"() => window.fightlog.lastResult().labels.length === {full['labels']}")
        self.assertTrue(page.is_hidden("#zoom-bar"))

    def test_a_series_switched_off_in_the_legend_stays_off_through_a_zoom(self):
        self.open_fight()
        page = self.page
        label = page.evaluate("() => window.fightlog.chart().data.datasets[0].label")
        self.switch_series(label, on=False)

        self.drag_across_chart(0.55, 0.8)
        self.assertTrue(self.series_off(label))

        # Switched back on, it stays on through the next redraw.
        self.switch_series(label, on=True)
        page.click("#zoom-reset")
        page.wait_for_function("window.fightlog.lastResult().window === null")
        page.wait_for_function(READY_JS)
        self.assertFalse(self.series_off(label))

    def choose(self, perspective: str):
        """Pick a perspective, and require the page to have loaded and drawn all of it."""
        self.page.select_option("#perspective", perspective)
        self.assert_page_drawn()

    def assert_page_drawn(self):
        self.page.wait_for_function(SETTLED_JS)
        self.assertRegex(self.page.inner_text("#analysis-status"), r"^\d+ logs · \d+ pilots$")
        shown = self.page.evaluate(CHART_JS)
        self.assertEqual((shown["rows"], shown["targets"]), (shown["pilots"], shown["expectedTargets"]))
        self.assertIn(self.page.locator("#perspective option:checked").inner_text().strip(), shown["caption"])
        deaths = self.page.evaluate(DEATHS_JS)
        self.assertEqual(deaths["markers"], deaths["expected"])
        return shown

    def test_a_pilot_known_only_from_a_killmail_leaves_the_page_working(self):
        """Nothing to draw but the deaths: the chart has no lines, and everything else still follows."""
        self.open_fight()
        page = self.page
        side = page.input_value("#perspective")
        self.choose(QUIET_PILOT)
        self.assertEqual(page.evaluate(CHART_JS)["lines"], 0)
        deaths = page.evaluate(DEATHS_JS)
        self.assertGreater(deaths["markers"], 10)

        # The markers answer to the mouse on the empty chart too.
        left, top = self.chart_origin()
        spot = deaths["hits"][len(deaths["hits"]) // 2]
        page.mouse.move(left + spot["x"], top + spot["y"])
        page.wait_for_selector(".fightlog-death-tip", state="visible")

        self.choose(side)
        self.assertGreaterEqual(page.evaluate(CHART_JS)["lines"], 3)

        # The choice is remembered: the fight opens with it, and can be switched away from again.
        self.choose(QUIET_PILOT)
        page.goto(self.live_server_url + self.fight_url)
        self.assert_page_drawn()
        self.assertEqual(page.input_value("#perspective"), QUIET_PILOT)
        self.choose(side)
        self.assertGreaterEqual(page.evaluate(CHART_JS)["lines"], 3)

    def test_dragging_across_a_chart_without_lines_zooms_the_page(self):
        self.open_fight()
        page = self.page
        self.choose(QUIET_PILOT)
        full = page.evaluate(CHART_JS)

        self.drag_across_chart(0.4, 0.8, release=False)
        self.assertTrue(page.locator(".fightlog-zoom-box").is_visible())
        self.assertIn("–", page.inner_text(".fightlog-zoom-box"))
        self.release_drag()
        zoomed = self.assert_page_drawn()
        self.assertEqual(zoomed["lines"], 0)
        self.assertAlmostEqual(zoomed["labels"], full["labels"] * 0.4, delta=2)
        self.assertGreater(page.evaluate(DEATHS_JS)["markers"], 0)

        page.click("#zoom-reset")
        self.assertEqual(self.assert_page_drawn(), full)

    def test_zooming_into_a_quiet_stretch_and_back(self):
        """Two minutes in which the pilot did nothing while others died."""
        self.open_fight()
        page = self.page
        self.choose("pilot:p:Pilot 013")
        full = page.evaluate(CHART_JS)
        quiet = page.evaluate(QUIET_STRETCH_JS, 12)
        self.assertIsNotNone(quiet)

        self.drag_across_chart(quiet["from"], quiet["to"])
        zoomed = self.assert_page_drawn()
        self.assertEqual((zoomed["labels"], zoomed["lines"]), (12, 0))
        self.assertGreater(page.evaluate(DEATHS_JS)["markers"], 0)

        page.click("#zoom-reset")
        self.assertEqual(self.assert_page_drawn(), full)
        self.assertGreater(full["lines"], 0)

    def test_tables_and_totals_show_when_the_chart_cannot_be_drawn(self):
        self.open_fight()
        page = self.page
        side = page.input_value("#perspective")
        # Fails half-way, when the new chart already holds the canvas.
        page.evaluate(
            "() => { window.RealChart = window.Chart; window.Chart = class extends window.RealChart {"
            " constructor(...args) { super(...args); throw new Error('no ink'); } }; }"
        )
        page.select_option("#perspective", "pilot:p:Pilot 013")
        page.wait_for_function(SETTLED_JS)
        self.assertRegex(page.inner_text("#analysis-status"), r"\d+ pilots · Couldn't draw the chart \(no ink\)\.$")
        shown = page.evaluate(CHART_JS)
        self.assertIsNone(shown["lines"])
        self.assertIn("Pilot 013", shown["caption"])
        self.assertEqual((shown["rows"], shown["targets"]), (shown["pilots"], shown["expectedTargets"]))
        self.assertTrue(page.is_hidden("#death-legend"))

        # Dragging where the chart was does nothing, and the next one that works is drawn as usual.
        box = page.locator("#timeline").bounding_box()
        page.mouse.move(box["x"] + box["width"] * 0.3, box["y"] + box["height"] * 0.5)
        page.mouse.down()
        page.mouse.move(box["x"] + box["width"] * 0.6, box["y"] + box["height"] * 0.5, steps=4)
        page.mouse.up()
        self.assertTrue(page.is_hidden("#zoom-bar"))
        page.evaluate("() => { window.Chart = window.RealChart; }")
        self.choose(side)
        self.assertGreaterEqual(page.evaluate(CHART_JS)["lines"], 3)
        self.assertTrue(page.is_visible("#death-legend"))


class LogChoiceTest(BrowserTestCase):
    """Which logs a visitor sees when the fight's logs change between visits."""

    @classmethod
    def setUpTestData(cls):
        cls.user = fleet_owner(permissions=ALL_PERMS)
        cls.other_user = make_user("viewer", [(91234567, "Some Viewer")])
        with offline():
            ingest_fixture(cls.user, FIVE_LOGS[:3])
        cls.fight = main_fight()
        cls.fight_url = reverse("fightlog:fight", args=[cls.fight.pk])
        cls.logs = sorted(cls.fight.engagements.values_list("log", flat=True).distinct())

    def setUp(self):
        # Results are kept by the fight's version, and each test takes it through the same numbers with other logs.
        version = mock.patch("fightlog.services.analysis.RESULT_VERSION", uuid4().hex)
        version.start()
        self.addCleanup(version.stop)
        clear_lru()
        self.addCleanup(clear_lru)
        super().setUp()

    def visit(self, query: str = "", page=None) -> dict:
        page = page or self.page
        page.goto(self.live_server_url + self.fight_url + query)
        return self.shown(page)

    def shown(self, page=None) -> dict:
        page = page or self.page
        page.wait_for_function(READY_JS)
        view = page.evaluate(LOGS_JS)
        self.assertEqual(view["ticked"], view["active"])
        return view

    def switch(self, log_id: int, on: bool) -> dict:
        self.page.set_checked(f".log-toggle[value='{log_id}']", on)
        return self.shown()

    def upload_another(self) -> int:
        """Someone uploads the next log of the fight, and it is processed."""
        before = set(CombatLog.objects.values_list("pk", flat=True))
        name = FIVE_LOGS[len(before)]
        # The live server's threads use this thread's database connection.
        with OneRequestAtATime.lock, offline(), self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("fightlog:api_upload"),
                {"file": SimpleUploadedFile(fixture_filename(name), fixture_bytes(name))},
            )
        self.assertEqual(response.status_code, 200, response.content)
        self.fight.refresh_from_db()
        self.assertTrue(self.fight.is_built)
        (new,) = set(self.fight.engagements.values_list("log", flat=True)) - before
        return new

    def set_excluded(self, log_id: int, excluded: bool):
        with OneRequestAtATime.lock:
            self.fight.log_exclusions.filter(log=log_id).delete()
            if excluded:
                self.fight.log_exclusions.create(log_id=log_id)

    def click_and_rebuild(self, log_id: int, prompt: str | None = None) -> dict:
        """The button in the log's row; what the page shows right after it, and again after the rebuild it starts."""
        page = self.page
        if prompt is not None:
            page.once("dialog", lambda dialog: dialog.accept(prompt))
        with self.captureOnCommitCallbacks() as rebuilds:
            with page.expect_navigation():
                page.click(f"tr[data-log-id='{log_id}'] button")
            before = self.shown()
        self.assertEqual(len(rebuilds), 1)
        # The page reloads by itself when the fight is built.
        with page.expect_navigation():
            with OneRequestAtATime.lock, offline():
                rebuilds[0]()
        after = self.shown()
        self.assertEqual(page.locator("#build-banner").count(), 0)
        self.assertEqual((after["active"], after["damage"]), (before["active"], before["damage"]))
        return after

    def test_a_returning_viewer_sees_logs_uploaded_after_the_first_visit(self):
        first = self.visit()
        self.assertEqual(first["active"], self.logs)
        new = self.upload_another()
        second = self.visit()
        self.assertEqual(second["active"], [*self.logs, new])
        self.assertGreater(second["damage"], first["damage"])
        # A link to a view with nothing switched says nothing about logs.
        self.assertEqual((first["address"], second["address"]), ({}, {}))

    def test_a_full_list_saved_by_an_older_version_is_forgotten(self):
        self.visit()
        self.page.evaluate(
            "([key, state]) => localStorage.setItem(key, JSON.stringify(state))",
            [
                f"fightlog-fight-{self.fight.pk}",
                {"logs": self.logs[:1], "perspective": f"log:{self.logs[1]}", "bucket": 30, "nonShips": True},
            ],
        )
        view = self.visit()
        self.assertEqual(view["active"], self.logs)
        self.assertEqual((view["address"], view["saved"]), ({}, NOTHING_SAVED))
        # The viewer's other choices stay.
        self.assertEqual(self.page.input_value("#perspective"), f"log:{self.logs[1]}")
        self.assertEqual(self.page.input_value("#bucket"), "30")
        self.assertTrue(self.page.is_checked("#non-ships"))

    def test_a_log_switched_off_stays_off_and_later_logs_come_in(self):
        off, *rest = self.logs
        self.visit()
        self.assertEqual(self.switch(off, on=False)["active"], rest)
        link = "?" + urlsplit(self.page.url).query
        new = self.upload_another()
        view = self.visit()
        self.assertEqual(view["active"], [*rest, new])
        self.assertEqual(view["address"], {"logs_off": str(off)})

        # The link sent before the upload gives someone else the same view, for that visit only.
        client = Client()
        client.force_login(self.other_user)
        page = self.new_browser(client)
        self.assertEqual(self.visit(link, page)["active"], [*rest, new])
        self.assertEqual(self.visit(page=page)["active"], [*self.logs, new])

    def test_excluding_a_log_shows_the_curator_the_new_numbers_at_once(self):
        log_id, *rest = self.logs
        before = self.visit()
        view = self.click_and_rebuild(log_id, prompt="bad clock")
        self.assertEqual(view["active"], rest)
        self.assertLess(view["damage"], before["damage"])
        self.assertEqual(view["address"], {})
        self.assertEqual(self.fight.log_exclusions.get(log=log_id).reason, "bad clock")

        # A curator who had a look at the excluded log and then takes it back in can exclude it again.
        view = self.switch(log_id, on=True)
        self.assertEqual((view["active"], view["address"]), (self.logs, {"logs_on": str(log_id)}))
        view = self.click_and_rebuild(log_id)
        self.assertEqual((view["active"], view["address"], view["damage"]), (self.logs, {}, before["damage"]))
        self.assertEqual(self.click_and_rebuild(log_id, prompt="bad clock after all")["active"], rest)

    def test_a_log_switched_off_by_the_viewer_and_excluded_by_a_curator_comes_back_with_the_curator(self):
        log_id, *rest = self.logs
        self.visit()
        self.switch(log_id, on=False)
        self.set_excluded(log_id, True)
        excluded = self.visit()
        self.assertEqual(excluded["active"], rest)
        self.set_excluded(log_id, False)
        self.assertEqual(self.visit()["active"], self.logs)
        # Off for everyone, there was no choice of the viewer's own left to keep.
        self.assertEqual((excluded["address"], excluded["saved"]), ({}, NOTHING_SAVED))

    def test_an_excluded_log_switched_on_by_the_viewer_stays_on_until_the_curator_takes_it_back(self):
        log_id, *rest = self.logs
        self.set_excluded(log_id, True)
        self.assertEqual(self.visit()["active"], rest)
        self.switch(log_id, on=True)
        own = self.visit()
        self.assertEqual(own["active"], self.logs)
        # On for everyone again, and off again when the curator excludes it once more.
        self.set_excluded(log_id, False)
        included = self.visit()
        self.assertEqual(included["active"], self.logs)
        self.set_excluded(log_id, True)
        self.assertEqual(self.visit()["active"], rest)
        self.assertEqual(own["address"], {"logs_on": str(log_id)})
        self.assertEqual((included["address"], included["saved"]), ({}, NOTHING_SAVED))

    def test_an_old_link_with_a_list_shows_those_logs_and_is_not_stored(self):
        *listed, unlisted = self.logs
        old_link = "?logs=" + ",".join(str(i) for i in listed)
        view = self.visit(old_link)
        self.assertEqual(view["active"], listed)
        self.page.reload()
        self.assertEqual(self.shown()["active"], listed)
        self.assertEqual(self.visit()["active"], self.logs)
        self.assertEqual((view["address"], view["saved"]), ({"logs_off": str(unlisted)}, NOTHING_SAVED))

        # A list stays a list when a log is added; what the address bar turned it into takes the new log in.
        new = self.upload_another()
        self.assertEqual(self.visit(old_link)["active"], listed)
        self.assertEqual(self.visit(f"?logs_off={unlisted}")["active"], [*listed, new])

    def test_switching_a_log_in_a_linked_view_stores_that_log_only(self):
        first, second, third = self.logs
        self.visit(f"?logs={first},{second}")
        view = self.switch(first, on=False)
        self.assertEqual(view["active"], [second])
        self.assertEqual(self.visit()["active"], [second, third])
        self.assertEqual(view["address"], {"logs_off": f"{first},{third}"})

    def test_a_reload_keeps_the_view_of_a_link_to_all_logs(self):
        """...for a viewer who switched a log off, too."""
        self.visit()
        self.switch(self.logs[0], on=False)
        self.assertEqual(self.visit("?logs=" + ",".join(str(i) for i in self.logs))["active"], self.logs)
        self.page.reload()
        self.assertEqual(self.shown()["active"], self.logs)
        self.assertEqual(self.visit()["active"], self.logs[1:])

    def test_logs_that_no_longer_exist_are_ignored(self):
        first, *rest = self.logs
        for query, active, address in (
            ("?logs=99999", self.logs, {}),
            (f"?logs=99999,{first}", [first], {"logs_off": ",".join(str(i) for i in rest)}),
            ("?logs_off=99999", self.logs, {}),
            ("?logs_on=99999", self.logs, {}),
            (f"?logs_off=99999,{first},x", rest, {"logs_off": str(first)}),
        ):
            with self.subTest(query=query):
                view = self.visit(query)
                self.assertEqual(view["active"], active)
                self.assertEqual((view["address"], view["saved"]), (address, NOTHING_SAVED))

    def test_a_link_from_a_viewer_who_switched_nothing_shows_the_default(self):
        """...also to one who did, and keeps doing so on a reload."""
        self.visit()
        link = "?" + urlsplit(self.page.url).query
        self.switch(self.logs[0], on=False)
        self.assertEqual(self.visit(link)["active"], self.logs)
        self.page.reload()
        self.assertEqual(self.shown()["active"], self.logs)
        self.assertEqual(self.visit()["active"], self.logs[1:])

    def test_a_log_switched_off_stays_off_when_no_other_is_left(self):
        off, *rest = self.logs
        self.visit()
        self.switch(off, on=False)
        for log_id in rest:
            self.set_excluded(log_id, True)
        view = self.visit()
        self.assertEqual((view["active"], view["damage"]), ([], 0))

    def test_with_every_log_off_the_boxes_stay_empty(self):
        self.visit()
        page = self.page
        for log_id in self.logs:
            with page.expect_request(lambda r: "/analysis/" in r.url) as request:
                page.uncheck(f".log-toggle[value='{log_id}']")
            page.wait_for_function(READY_JS)
        self.assertEqual(parse_qs(urlsplit(request.value.url).query, keep_blank_values=True)["logs"], [""])
        for _ in range(2):
            view = page.evaluate(LOGS_JS)
            self.assertEqual(view["ticked"], [])
            self.assertEqual((view["active"], view["damage"]), ([], 0))
            page.reload()
            page.wait_for_function(READY_JS)
        self.assertEqual(view["address"], {"logs_off": ",".join(str(i) for i in self.logs)})


class FightListTest(BrowserTestCase):
    """The curator's tick boxes in the fight list (list.js)."""

    def open_list(self, query: str = ""):
        self.page.goto(self.live_server_url + reverse("fightlog:index") + query)

    def submit(self, button: str, accept: bool = True):
        self.page.once("dialog", lambda dialog: dialog.accept() if accept else dialog.dismiss())
        if not accept:
            self.page.click(button)
            return
        with self.page.expect_navigation():
            self.page.click(button)

    def test_ticked_fights_are_deleted_and_restored(self):
        page = self.page
        self.open_list()
        boxes = page.locator(".bulk-check")
        total = boxes.count()
        self.assertGreater(total, 0)
        self.assertTrue(page.is_disabled("#bulk-delete"))
        self.assertEqual(page.locator("#bulk-restore").count(), 0)

        # Ticking enables Delete; the header box follows the rows.
        boxes.first.check()
        self.assertTrue(page.is_enabled("#bulk-delete"))
        self.assertIn("1 selected", page.inner_text("#bulk-count"))
        boxes.first.uncheck()
        self.assertTrue(page.is_disabled("#bulk-delete"))
        page.check("#bulk-all")
        self.assertEqual(page.locator(".bulk-check:checked").count(), total)
        self.assertIn(f"{total} selected", page.inner_text("#bulk-count"))

        # Declining the confirmation deletes nothing.
        page.fill("#bulk-form [name=reason]", "test fleet")
        self.submit("#bulk-delete", accept=False)
        self.assertEqual(Fight.objects.filter(deleted_at__isnull=False).count(), 0)

        self.submit("#bulk-delete")
        self.assertEqual(Fight.objects.filter(deleted_reason="test fleet").count(), total)
        self.assertEqual(page.locator(".bulk-check").count(), 0)
        # Said once: Alliance Auth's base template shows the messages, the plugin's must not repeat them.
        self.assertEqual(page.locator(".alert", has_text=f"Deleted {total} fight").count(), 1)

        # With "Show deleted" they are back in the list, marked, and can only be restored.
        page.check("#f-deleted")
        with page.expect_navigation():
            page.click("#fight-search button[type=submit]")
        self.assertEqual(page.locator(".bulk-check[data-deleted='1']").count(), total)
        self.assertIn("test fleet", page.inner_text("#fight-table"))
        page.check("#bulk-all")
        self.assertTrue(page.is_disabled("#bulk-delete"))
        self.assertTrue(page.is_enabled("#bulk-restore"))
        with page.expect_navigation():
            page.click("#bulk-restore")  # restoring asks for no confirmation
        self.assertEqual(Fight.objects.filter(deleted_at__isnull=False).count(), 0)
        self.assertIn("deleted=on", page.url)
        self.assertEqual(page.locator(".bulk-check[data-deleted='0']").count(), total)

    def test_delete_restore_and_purge_from_the_fight_page(self):
        page = self.page
        page.goto(self.live_server_url + self.fight_url)
        page.wait_for_function(READY_JS)
        page.fill("#delete-form [name=reason]", "wrong fight")
        with page.expect_navigation():
            page.click("#delete-form button")
        page.wait_for_function(READY_JS)  # curators still get the whole page
        self.assertIn("wrong fight", page.inner_text("#deleted-banner"))
        self.assertEqual(page.locator("#delete-form").count(), 0)

        with page.expect_navigation():
            page.click("#deleted-banner >> text=Restore")
        self.assertEqual(page.locator("#deleted-banner").count(), 0)
        self.assertEqual(Fight.objects.filter(deleted_at__isnull=False).count(), 0)

        with page.expect_navigation():
            page.click("#delete-form button")
        fights = Fight.objects.count()
        self.submit("#deleted-banner >> text=Delete for good now", accept=False)
        self.assertEqual(Fight.objects.count(), fights)
        self.submit("#deleted-banner >> text=Delete for good now")
        self.assertEqual(Fight.objects.count(), fights - 1)
        self.assertEqual(page.locator(".alert", has_text="for good").count(), 1)
