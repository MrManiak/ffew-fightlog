"""Browser tests: the fight page's JavaScript on the reference fight, in headless Chromium against a live server.

Skipped when Playwright isn't installed. To run them:

    pip install playwright && playwright install chromium
    python runtests.py fightlog.tests.test_browser

or `tox -e browser`, as CI does.

The pages load Bootstrap, Chart.js and DataTables from their CDNs, as Alliance Auth's bundles do.
"""

import html
import math
import os
import re
import tempfile
import threading
import time
from datetime import timedelta
from itertools import combinations
from pathlib import Path
from unittest import mock, skipUnless
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from django.conf import settings
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models import F
from django.test import Client, TestCase
from django.urls import reverse

from allianceauth.theme.bootstrap.auth_hooks import BootstrapDarkThemeHook

from fightlog.models import CombatLog, DiscordWebhook, Fight, FightKillmail, Killmail
from fightlog.services import curation, ingest, zkb
from fightlog.services.analysis import clear_lru
from fightlog.services.rebuild import rebuild_fight

from .test_parser import DMG_IN, DMG_OUT, HEADER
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

# The last row of each side's table, beside the sums of what the analysis says about the side's pilots.
SIDE_TOTALS_JS = """() => {
    const text = (cells) => Array.from(cells).map((cell) => cell.textContent.trim());
    return Array.from(document.querySelectorAll('table.fl-pilots')).map((table) => {
        const rows = window.fightlog.lastResult().pilots.filter((p) => String(p.side ?? 'unknown') === table.dataset.side);
        const sum = (...values) => rows.reduce((n, p) => values.reduce((m, value) => m + value(p), n), 0);
        const all = (...names) => sum(...names.map((name) => (p) => p[name])).toLocaleString();
        const reps = (name) => sum(...['shield', 'armor', 'hull'].map((type) => (p) => p[name][type])).toLocaleString();
        const [hits, misses] = [sum((p) => p.hits), sum((p) => p.misses)];
        const foot = text(table.querySelectorAll('tfoot td'));
        return {
            shown: Object.fromEntries(text(table.querySelectorAll('thead th')).map((head, i) => [head, foot[i]])),
            expected: {
                'Pilot': 'Total', 'Ships': '', 'Corp': '', 'Log': '',
                'Dmg out': all('damage_out'), 'Dmg in': all('damage_in'), 'FF out': all('ff_out'), 'FF in': all('ff_in'),
                'Dmg to missiles': all('missile_out'), 'Hit %': hits + misses ? `${Number((100 * hits / (hits + misses)).toFixed(1))}%` : 'n/a',
                'Reps out': reps('rep_out'), 'Reps in': reps('rep_in'), 'Cap out': all('cap_out'), 'Cap in': all('cap_in'),
                'Neut out': all('neut_out', 'nos_out'), 'Neut in': all('neut_in', 'nos_in'),
                'Jams out/in': `${sum((p) => p.jam_out)}/${sum((p) => p.jam_in)}`,
                'Tackle out/in': `${sum((p) => p.tackle_out)}/${sum((p) => p.tackle_in)}`,
            },
        };
    });
}"""

# The pilot with the most kinds of hits, and how the table shows them.
HIT_QUALITY_JS = """() => {
    const words = ['', 'Grazes', 'Glances Off', 'Hits', 'Penetrates', 'Smashes', 'Wrecks'];
    const kinds = (p) => p.quality.filter((n) => n).length;
    const pilots = window.fightlog.lastResult().pilots;
    const p = pilots.reduce((a, b) => (kinds(b) > kinds(a) || (kinds(b) === kinds(a) && b.misses > a.misses) ? b : a));
    const row = document.querySelector(`a.fl-pilot[data-key="${p.key}"]`).closest('tr');
    const heads = Array.from(row.closest('table').querySelectorAll('thead th')).map((th) => th.textContent.trim());
    const cell = (name) => row.children[heads.indexOf(name)];
    return {
        key: p.key, hits: p.hits, misses: p.misses, counted: p.quality.reduce((a, b) => a + b, 0),
        quality: p.quality.map((n, i) => [words[i], n]).filter(([, n]) => n).reverse()
            .map(([word, n]) => `${word} ${n.toLocaleString()}`),
        text: cell('Hit %').textContent, title: cell('Hit %').title,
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

# All that the chart can have, in the order of its legend.
LINES = ["damage_out", "damage_in", "rep_out", "rep_in", "neut_out", "neut_in", "cap_out", "cap_in"]
LINES += ["jam_out", "jam_in", "tackle_out", "tackle_in", "friendly_fire", "missile_out"]

# Notes down the colours of all that is written and filled on the chart.
NOTE_INK_JS = """() => {
    window.inks = {fillText: new Set(), fill: new Set()};
    Object.entries(window.inks).forEach(([name, seen]) => {
        const draw = CanvasRenderingContext2D.prototype[name];
        CanvasRenderingContext2D.prototype[name] = function (...args) {
            seen.add(this.fillStyle);
            return draw.apply(this, args);
        };
    });
}"""

COLORS_JS = """() => {
    const c = window.fightlog.chart();
    Object.values(window.inks).forEach((seen) => seen.clear());
    c.draw();
    return {
        card: getComputedStyle(document.querySelector('#timeline').closest('.card')).backgroundColor,
        text: Array.from(window.inks.fillText),
        marks: Array.from(window.inks.fill),
        lines: Object.fromEntries(c.data.datasets.map((d) => [d.key, d.borderColor])),
        dashed: c.data.datasets.filter((d) => d.borderDash.length).map((d) => d.key),
        grid: c.scales.amount.options.grid.color,
        swatches: Object.fromEntries(Array.from(document.querySelectorAll('#totals [data-total]')).map((tile) =>
            [tile.dataset.total, Array.from(tile.querySelectorAll('.rounded')).map((s) => getComputedStyle(s).backgroundColor)])),
        deaths: Array.from(document.querySelectorAll('#death-legend svg > *')).map((s) => getComputedStyle(s).fill),
    };
}"""


# Whatever is dropped becomes a folder with a file and a folder in it that can't be read.
UNREADABLE_JS = """() => {
    const folder = (name, batches) => ({
        name, isDirectory: true,
        createReader: () => ({ readEntries: (ok, failed) => batches.length ? ok(batches.shift()) : failed() }),
    });
    const file = { name: "20261025_195145_90000001.txt", isFile: true, file: (ok, failed) => failed() };
    DataTransferItem.prototype.webkitGetAsEntry = () => folder("Gamelogs", [[file, folder("locked", [])], []]);
}"""


def rgba(color: str) -> list[float]:
    """The red, green, blue (0 to 255) and alpha of #rrggbb, rgb() or rgba()."""
    if color.startswith("#"):
        return [int(color[i : i + 2], 16) for i in (1, 3, 5)] + [1]
    parts = [float(part) for part in re.findall(r"[\d.]+", color)]
    return parts if len(parts) == 4 else [*parts, 1]


def contrast(color: str, background: str) -> float:
    """The contrast ratio of WCAG 2, for a colour that can be see-through on one that isn't."""
    *behind, _ = rgba(background)
    *front, alpha = rgba(color)
    levels = []
    for rgb in ([f * alpha + b * (1 - alpha) for f, b in zip(front, behind)], behind):
        linear = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in (c / 255 for c in rgb)]
        levels.append(0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2] + 0.05)
    return max(levels) / min(levels)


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
        context = self.browser.new_context(viewport={"width": 1400, "height": 1000}, locale="en-US")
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

    @staticmethod
    def give_cap(route):
        """The reference fight has no cap transfers, and no side of which every pilot uploaded: make some up."""
        response = route.fetch()
        result = response.json()
        ours = next(side["id"] for side in result["sides"] if side["friendly"])
        for number, pilot in enumerate(result["pilots"]):
            pilot.update(cap_out=1000 + number, cap_in=7 * number)
            if pilot["side"] == ours:
                pilot["states"]["default"] = "complete"
        route.fulfill(response=response, json=result)

    def test_each_table_ends_with_the_totals_of_the_side(self):
        page = self.page
        page.route("**/analysis/?*", self.give_cap)
        self.open_fight()
        whole = page.evaluate(SIDE_TOTALS_JS)
        self.assertGreaterEqual(len(whole), 2)
        for side in whole:
            self.assertEqual(side["shown"], side["expected"])
        for column in ("Dmg out", "Reps in", "Cap out", "Cap in", "Neut in"):
            self.assertNotEqual({side["shown"][column] for side in whole}, {"0"}, column)
        cap = "(row) => Array.from(row.children).slice(-7, -5).map((cell) => cell.textContent)"
        cells = page.locator("table.fl-pilots tbody tr").evaluate_all(f"(rows) => rows.map({cap})")
        pilots = page.evaluate("() => window.fightlog.lastResult().pilots.map((p) => [p.cap_out, p.cap_in])")
        self.assertEqual(sorted(cells), sorted([f"{out:,}", f"{into:,}"] for out, into in pilots))
        # A total is grey when something in it is partial.
        ours = main_fight().sides.get(is_friendly=True).pk
        for table in page.locator("table.fl-pilots").all():
            total = table.locator("tfoot tr").get_attribute("class").split()
            self.assertEqual("fl-partial" in total, table.get_attribute("data-side") != str(ours))
        # They stay at the end when the table is sorted the other way round, and follow the time window.
        table = page.locator("table.fl-pilots").first
        read_damage = "(rows) => rows.map((row) => Number(row.children[3].dataset.order))"
        damage = table.locator("tbody tr").evaluate_all(read_damage)
        head = table.locator("thead th", has_text="Dmg out")
        head.click()  # takes the sorting off
        head.click()
        table.locator("thead th[aria-sort=ascending]").wait_for()
        self.assertEqual(table.locator("tbody tr").evaluate_all(read_damage), sorted(damage))
        self.assertNotEqual(damage, sorted(damage))
        self.assertEqual(page.evaluate(SIDE_TOTALS_JS), whole)
        self.drag_across_chart(0.3, 0.6)
        window = page.evaluate(SIDE_TOTALS_JS)
        self.assertNotEqual(window, whole)
        for side in window:
            self.assertEqual(side["shown"], side["expected"])

    def test_how_well_the_shots_hit(self):
        self.open_fight()
        page = self.page
        shown = page.evaluate(HIT_QUALITY_JS)
        self.assertEqual(shown["counted"], shown["hits"])
        self.assertGreaterEqual(len(shown["quality"]), 3)
        quality = " · ".join(shown["quality"])
        self.assertEqual(shown["title"], f"{shown['hits']:,} hits, {shown['misses']:,} misses. {quality}")
        self.assertEqual(shown["text"], f"{round(100 * shown['hits'] / (shown['hits'] + shown['misses']), 1):g}%")

        # The pop-up has it for each weapon, and adds up to the same.
        page.locator(f'table.fl-pilots a.fl-pilot[data-key="{shown["key"]}"]').click()
        page.wait_for_selector("#weapons-table tfoot")
        self.assertEqual(page.inner_text("#hit-quality"), f"Hits by quality: {quality}")
        column = page.locator("#weapons-table thead th").all_inner_texts().index("Hit %")
        total = page.locator("#weapons-table tfoot td").nth(column)
        self.assertEqual((total.inner_text(), total.get_attribute("title")), (shown["text"], shown["title"]))
        for row in page.locator("#weapons-table tbody tr").all():
            hits, misses = (int(row.locator("td").nth(column + i).inner_text()) for i in (-2, -1))
            pct = f"{math.floor(1000 * hits / (hits + misses) + 0.5) / 10:g}%" if hits + misses else "n/a"
            self.assertEqual(row.locator("td").nth(column).inner_text(), pct)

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


class ChartColorsTest(BrowserTestCase):
    """The chart on the themes of Alliance Auth that a user can pick in the menu."""

    def open_with(self, theme: str) -> dict:
        """Open the fight with every line in the chart, and zoom in until the deaths have names."""
        session = self.client.session
        session["THEME"] = theme  # where Alliance Auth keeps the choice
        session.save()
        self.page.add_init_script(f"({NOTE_INK_JS})()")
        self.page.route("**/analysis/?*", self.fill_every_line)
        self.open_fight()
        self.drag_across_chart(0.55, 0.8)
        self.assertGreater(self.page.evaluate(DEATHS_JS)["labelled"], 0)
        # Without the tooltip, which has a background of its own.
        self.page.mouse.move(0, 0)
        self.page.wait_for_function(TOOLTIP_QUIET_JS)
        return self.page.evaluate(COLORS_JS)

    @staticmethod
    def fill_every_line(route):
        """Give every line a value, and some of the deaths no side."""
        response = route.fetch()
        result = response.json()
        for name in LINES:
            result["series"][name][0] = result["series"][name][0] or 1
        for kill in result["kills"][::3]:
            kill["side"] = None
        route.fulfill(response=response, json=result)

    def assert_readable(self, colors: dict):
        card = colors["card"]
        self.assertEqual(list(colors["lines"]), LINES)
        for (one, a), (other, b) in combinations(colors["lines"].items(), 2):
            self.assertGreater(math.dist(rgba(a)[:3], rgba(b)[:3]), 35, f"{one} and {other} look the same")
        for name, color in colors["lines"].items():
            self.assertGreaterEqual(contrast(color, card), 3, f"{name}: {color} on {card}")
        self.assertTrue(colors["text"])
        for color in colors["text"]:
            self.assertGreaterEqual(contrast(color, card), 4.5, f"text: {color} on {card}")
        # The death markers, on the chart and in the line below it, and the colours in the chart's legend.
        self.assertEqual(len(colors["deaths"]), 3)
        for color in colors["marks"] + colors["deaths"]:
            self.assertGreaterEqual(contrast(color, card), 3, f"mark: {color} on {card}")
        # The grid shows, and stays behind the lines.
        self.assertTrue(1.2 < contrast(colors["grid"], card) < 2, colors["grid"])
        # The totals above the chart have the colours of its lines.
        shown = {name: [rgba(color) for color in swatches] for name, swatches in colors["swatches"].items()}
        self.assertEqual(colors["dashed"], ["cap_out", "cap_in"])  # beside the reps, which are blue too
        lines = {name: rgba(color) for name, color in colors["lines"].items()}
        self.assertEqual(shown["Damage"], [lines["damage_out"], lines["damage_in"]])
        self.assertEqual(shown["Reps"], [lines["rep_out"], lines["rep_in"]])
        self.assertEqual(shown["Friendly fire"], [lines["friendly_fire"]])
        self.assertEqual(shown["Cap transfers (GJ)"], [lines["cap_out"], lines["cap_in"]])

    def test_light_theme(self):
        colors = self.open_with("allianceauth.theme.flatly.auth_hooks.FlatlyThemeHook")
        self.assertEqual(colors["card"], "rgb(255, 255, 255)")
        self.assert_readable(colors)

    def test_dark_theme_that_does_not_say_so(self):
        colors = self.open_with("allianceauth.theme.darkly.auth_hooks.DarklyThemeHook")
        self.assertEqual(colors["card"], "rgb(48, 48, 48)")
        self.assertIsNone(self.page.get_attribute("html", "data-bs-theme"))
        self.assert_readable(colors)

    def test_dark_theme_of_bootstrap(self):
        colors = self.open_with(BootstrapDarkThemeHook().get_name())
        self.assertEqual(colors["card"], "rgb(33, 37, 41)")
        self.assert_readable(colors)


class EventListTest(BrowserTestCase):
    """The lists of events, behind a point of the chart and in a pilot's pop-up."""

    def click_busiest_point(self) -> tuple[str, dict]:
        """Click the bucket with the most damage. Returns the pop-up's title and the damage by line there."""
        self.page.wait_for_function(READY_JS)
        spot = self.page.evaluate(
            "() => { const c = window.fightlog.chart(); const s = window.fightlog.lastResult().series;"
            " const lines = ['damage_out', 'damage_in', 'friendly_fire', 'missile_out'];"
            " const at = (i) => Object.fromEntries(lines.map((name) => [name, s[name][i]]));"
            " const sums = s.damage_out.map((_, i) => lines.reduce((sum, name) => sum + s[name][i], 0));"
            " const i = sums.indexOf(Math.max(...sums));"
            " return {x: c.scales.x.getPixelForValue(i), damage: at(i)}; }"
        )
        box = self.page.locator("#timeline").bounding_box()
        self.page.mouse.click(box["x"] + spot["x"], box["y"] + box["height"] * 0.5)
        self.page.wait_for_selector("#drill-modal.show #events-table")
        return self.page.inner_text("#drill-title"), spot["damage"]

    def rows(self) -> list[dict]:
        return self.page.evaluate(
            "() => Array.from(document.querySelectorAll('#events-table tbody tr')).map((row) => {"
            " const [, kind, src, tgt, , amount] = Array.from(row.children).map((cell) => cell.textContent.trim());"
            " return {kind: kind.split(' ')[0], src, tgt, amount: Number(amount.replace(/\\D/g, ''))}; })"
        )

    def test_a_point_of_the_chart_lists_the_events_of_the_chosen_pilot_or_log(self):
        self.open_fight()
        page = self.page
        page.check("#non-ships")  # the list has the hits on drones too
        for choice in ("optgroup[label=Pilots] option", "optgroup[label=Logs] option"):
            option = page.locator(f"#perspective {choice}", has_text="Pilot 001").first
            with self.subTest(perspective=option.get_attribute("value")):
                page.select_option("#perspective", option.get_attribute("value"))
                page.wait_for_function(SETTLED_JS)
                title, damage = self.click_busiest_point()
                rows = self.rows()
                self.assertTrue(title.endswith(f"({len(rows)})"), title)
                self.assertEqual(sum(row["amount"] for row in rows if row["kind"] == "damage"), sum(damage.values()))
                self.assertGreater(damage["damage_out"], 0)
                self.assertEqual([row for row in rows if "Pilot 001" not in (row["src"], row["tgt"])], [])
                self.close_modal()

    def test_a_list_that_is_cut_off_says_so(self):
        self.open_fight()
        page = self.page
        page.route("**/events/?*", lambda route: route.continue_(url=route.request.url.replace("limit=500", "limit=7")))
        title, _ = self.click_busiest_point()
        self.assertEqual(len(self.rows()), 7)
        self.assertRegex(title, r"\(first 7 of [\d,]+ events\)$")
        self.close_modal()

        # The pilot's list ends after 300.
        page.locator('a.fl-pilot[data-key="p:Pilot 001"]').first.click()
        page.wait_for_selector("#drill-modal.show #weapons-table")
        heading = page.locator("#drill-body h6", has_text=re.compile("^Events"))
        self.assertEqual(len(self.rows()), 300)
        self.assertRegex(heading.inner_text(), r"^Events \(first 300 of [\d,]+ events\)$")


class AskFirstTest(BrowserTestCase):
    """The buttons that ask something before they do it: a "no" must leave them working."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.fight = main_fight()
        cls.webhook = DiscordWebhook.objects.create(name="ops", url="https://discord.invalid/1")

    def answer(self, press, reply: str | None) -> list[str]:
        """Press the button and answer: None cancels. Returns the questions."""
        asked = []

        def on_dialog(dialog):
            asked.append(dialog.message)
            if reply is None:
                dialog.dismiss()
            else:
                dialog.accept(reply)

        self.page.once("dialog", on_dialog)
        if reply is None:
            press()
        else:
            with self.page.expect_navigation(timeout=10000):
                press()
            self.page.wait_for_function(READY_JS)
        return asked

    def test_exclude_after_a_no(self):
        self.open_fight()
        log_id = self.page.locator("#log-panel tbody tr").first.get_attribute("data-log-id")
        button = self.page.locator(f"tr[data-log-id='{log_id}'] button", has_text="Exclude for everyone")
        question = ["Why exclude this log for everyone?"]
        self.assertEqual(self.answer(button.click, None), question)
        self.assertEqual(self.answer(lambda: button.press("Enter"), None), question)
        self.assertFalse(self.fight.log_exclusions.exists())
        self.assertEqual(self.answer(lambda: button.press("Enter"), "bad clock"), question)
        exclusion = self.fight.log_exclusions.get()
        self.assertEqual((str(exclusion.log_id), exclusion.reason), (log_id, "bad clock"))

    def test_delete_a_log_after_a_no(self):
        self.open_fight()
        rows = self.page.locator("#log-panel tbody tr")
        count, log_id = rows.count(), rows.first.get_attribute("data-log-id")
        button = self.page.locator(f"tr[data-log-id='{log_id}'] button", has_text="Delete")
        question = ["Delete this log for everyone, from every fight it is in? This cannot be undone."]
        self.assertEqual(self.answer(button.click, None), question)
        self.assertEqual(self.answer(lambda: button.press("Enter"), None), question)
        self.assertTrue(CombatLog.objects.filter(pk=log_id).exists())
        self.assertEqual(self.answer(button.click, ""), question)
        self.assertFalse(CombatLog.objects.filter(pk=log_id).exists())
        self.assertEqual(urlsplit(self.page.url).path, self.fight_url)  # and back on the page
        self.assertEqual((rows.count(), button.count()), (count - 1, 0))

    def test_post_to_discord_again_after_a_no(self):
        button = self.page.locator("#discord-form button")
        with mock.patch("fightlog.tasks.post_fight_to_discord.apply_async") as send:
            self.open_fight()
            with self.page.expect_navigation():
                button.click()  # the first time it doesn't ask
            self.page.wait_for_function(READY_JS)
            self.assertEqual(self.fight.discord_posts.count(), 1)
            question = ["This fight was already posted. Post it again?"]
            self.assertEqual(self.answer(button.click, None), question)
            self.assertEqual(self.answer(lambda: button.press("Enter"), None), question)
            self.assertEqual(self.fight.discord_posts.count(), 1)
            self.assertEqual(self.answer(button.click, ""), question)
            self.assertEqual(self.fight.discord_posts.count(), 2)
            self.assertEqual(send.call_count, 2)


class HostileNamesTest(BrowserTestCase):
    """Whoever forges a log chooses every name in it, and curators name the sides. A name with HTML in it is text."""

    # Closes the attribute or the tag it lands in, and opens a tag of its own. Short enough for a ticker.
    TAG = '"><x-y>'
    ME, FOE, SHIP, GUN, SIDE = f"Me {TAG}", f"Foe {TAG}", f"Rifter {TAG}", f"Gun {TAG}", f"Side {TAG}"
    LABEL = f"{FOE}[{TAG}]({SHIP})"

    @classmethod
    def setUpTestData(cls):
        cls.user = fleet_owner(permissions=ALL_PERMS)
        lines = [HEADER.replace("Pilot Listener", cls.ME)]
        for second in range(10):
            for hit in (DMG_OUT, DMG_IN):
                text = hit.format(n=100, label=html.escape(cls.LABEL), weapon=html.escape(cls.GUN), q="Hits")
                lines.append(f"[ 2026.10.25 20:19:{second:02d} ] (combat) {text}\n")
        with offline():
            log = ingest.accept_upload(cls.user, "20261025_195145_90000001.txt", "".join(lines).encode()).log
            ingest.process_log(log)
            fight = Fight.objects.get()
            rebuild_fight(fight.pk)
        # What a log can't bring: an alliance, which only ESI and overview labels tell, a side's name and a loss.
        fight.participants.update(alliance_ticker=cls.TAG)
        fight.sides.update(name=cls.SIDE)
        killmail = Killmail.objects.create(id=1, hash="1", time=fight.start_at + timedelta(seconds=5))
        victim = fight.participants.get(name=cls.FOE)
        FightKillmail.objects.create(fight=fight, killmail=killmail, victim_participant=victim)
        cls.fight_url = fight.get_absolute_url()

    def assert_text(self, selector: str, *texts: str):
        self.assertEqual(self.page.locator("x-y").count(), 0, f"HTML from a name around {selector}")
        shown = self.page.locator(selector).first.inner_text()
        for text in texts:
            self.assertIn(text, shown, selector)

    def test_names_are_shown_as_text(self):
        self.open_fight()
        page = self.page
        self.assert_text("#side-tables", self.ME, self.FOE, self.SHIP, self.TAG, self.SIDE)
        self.assert_text("#targets", self.ME, self.FOE, self.SIDE)
        self.assert_text("#log-panel", self.ME)

        left, top = self.chart_origin()
        [death] = page.evaluate(DEATHS_JS)["hits"]
        page.mouse.move(left + death["x"], top + death["y"])
        page.wait_for_selector(".fightlog-death-tip", state="visible")
        self.assert_text(".fightlog-death-tip", self.FOE, self.SIDE)

        for choice in ("optgroup[label=Pilots] option", "optgroup[label=Logs] option"):
            page.select_option("#perspective", page.locator(f"#perspective {choice}").first.get_attribute("value"))
            page.wait_for_function(SETTLED_JS)
            page.wait_for_function("(tag) => document.querySelector('#totals').textContent.includes(tag)", arg=self.TAG)
            self.assert_text("#totals", self.TAG)

        page.locator("#side-tables a.fl-pilot", has_text="Foe").click()
        page.wait_for_selector("#drill-modal.show #events-table")
        self.assert_text("#drill-title", self.FOE)
        self.assert_text("#drill-body", self.ME, self.SHIP, self.TAG, self.SIDE)
        self.assert_text("#weapons-table", self.GUN)
        self.assert_text("#events-table", self.ME, self.FOE, self.GUN)
        raw = page.locator("#events-table td[title]").evaluate_all("(cells) => cells.map((cell) => cell.title)")
        self.assertIn(self.LABEL, raw)


class MergeFormTest(BrowserTestCase):
    """Merging from the fight page. A merge can't be undone completely, so it takes a choice."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.fight = main_fight()
        start = cls.fight.end_at + timedelta(minutes=30)
        cls.later = Fight.objects.create(title="later", start_at=start, end_at=start + timedelta(minutes=5))

    def test_enter_in_the_empty_number_field_merges_nothing(self):
        self.open_fight()
        with self.page.expect_navigation():
            self.page.press("form[action$='/edit/merge/'] [name=number]", "Enter")
        self.page.wait_for_function(READY_JS)
        self.assertIn("Pick a fight or fill in its number.", self.page.inner_text("body"))
        self.assertTrue(Fight.objects.filter(pk=self.later.pk).exists())

    def test_the_picked_fight_is_merged(self):
        self.open_fight()
        self.page.select_option("form[action$='/edit/merge/'] [name=other]", str(self.later.pk))
        with self.page.expect_navigation():
            self.page.click("form[action$='/edit/merge/'] button")
        self.page.wait_for_function(READY_JS)
        self.assertFalse(Fight.objects.filter(pk=self.later.pk).exists())
        self.assertIn(self.fight_url, self.page.url)


class RebuildDoneTest(BrowserTestCase):
    """A page that was opened while the fight was being rebuilt."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.fight = main_fight()
        cls.fight.notes = "first line\r\nsecond line"
        cls.fight.data_version += 1
        cls.fight.save()

    def open_unbuilt(self):
        self.set_built(False)
        self.page.add_init_script(
            "{ const wait = window.setInterval;"
            " window.setInterval = (f, ms, ...rest) => wait(f, ms === 4000 ? 200 : ms, ...rest); }"
        )
        self.open_fight()
        self.assertIn("being rebuilt", self.page.inner_text("#build-banner"))
        self.page.evaluate("() => { window.sameVisit = true; }")

    def set_built(self, built: bool):
        with OneRequestAtATime.lock:
            Fight.objects.filter(pk=self.fight.pk).update(built_version=F("data_version") - (0 if built else 1))

    def finish(self):
        """The rebuild ends. Waits until the page has seen it, in whichever way it reacts."""
        self.set_built(True)
        self.page.wait_for_function(
            "() => !window.sameVisit || !document.getElementById('build-banner').innerText.includes('being rebuilt')"
        )

    def assert_waits(self):
        """The page didn't reload, but offers to."""
        self.assertTrue(self.page.evaluate("() => window.sameVisit"))
        self.assertTrue(self.page.is_visible("#build-banner"))
        self.assertRegex(self.page.inner_text("#build-banner"), "^New data is ready")

    def test_it_reloads_by_itself_when_nothing_would_be_lost(self):
        self.open_unbuilt()
        page = self.page
        # These choices are kept in the address, and a text put back as it was is nothing new.
        page.locator(".log-toggle").first.uncheck()
        page.select_option("#bucket", "30")
        page.select_option("#perspective", index=1)
        page.fill("#e-title", "something else")
        page.fill("#e-title", self.fight.title)
        page.wait_for_function(READY_JS)
        with page.expect_navigation():
            self.finish()
        page.wait_for_function(READY_JS)
        self.assertEqual(page.locator("#build-banner").count(), 0)
        self.assertEqual(page.input_value("#bucket"), "30")

    def test_it_asks_while_a_form_has_unsaved_input(self):
        page = self.page
        for name, change, value in (
            ("text", lambda: page.fill("#e-title", "Our best fight"), "() => document.getElementById('e-title').value"),
            ("textarea", lambda: page.fill("#e-notes", "x"), "() => document.getElementById('e-notes').value"),
            (
                "select",
                lambda: page.select_option("select[name=side]", "auto"),
                "() => document.querySelector('select[name=side]').value",
            ),
            (
                "multiple select",
                lambda: page.select_option("#e-side-keys", ["p:Pilot 001", "p:Pilot 006"]),
                "() => document.getElementById('e-side-keys').selectedOptions.length",
            ),
        ):
            with self.subTest(field=name):
                self.open_unbuilt()
                change()
                typed = page.evaluate(value)
                self.finish()
                self.assert_waits()
                self.assertEqual(page.evaluate(value), typed)
                with page.expect_navigation():
                    page.click("#build-banner button")
                page.wait_for_function(READY_JS)
                self.assertEqual(page.locator("#build-banner").count(), 0)

    def test_it_asks_while_the_pop_up_is_open(self):
        self.open_unbuilt()
        self.page.locator("a.fl-pilot").first.click()
        self.page.wait_for_selector("#drill-modal.show #weapons-table")
        self.finish()
        self.assert_waits()
        self.assertTrue(self.page.is_visible("#weapons-table"))
        # Once it is closed, nothing would be lost any more. The banner is far above, out of sight.
        self.page.wait_for_timeout(600)  # Bootstrap ignores Escape while the pop-up fades in
        with self.page.expect_navigation():
            self.page.keyboard.press("Escape")
        self.page.wait_for_function(READY_JS)
        self.assertEqual(self.page.locator("#build-banner").count(), 0)

    def test_a_form_can_be_sent_when_the_new_data_is_ready(self):
        self.open_unbuilt()
        self.page.fill("#e-title", "Our best fight")
        self.finish()
        self.assert_waits()
        with self.page.expect_navigation():
            self.page.press("#e-title", "Enter")
        self.page.wait_for_function(READY_JS)
        self.assertEqual(self.page.inner_text("#fight-title"), "Our best fight")

    def test_a_form_on_its_way_is_not_stopped(self):
        self.open_unbuilt()
        page = self.page
        held = []
        page.route("**/edit/exclude/", lambda route: held.append(route))
        page.once("dialog", lambda dialog: dialog.accept("bad clock"))
        page.locator("#log-panel button").first.click(no_wait_after=True)
        page.wait_for_timeout(300)
        self.assertEqual(len(held), 1)
        self.set_built(True)
        # Not finish(): Chromium answers no questions about a page that is being left.
        page.wait_for_timeout(700)
        with page.expect_navigation():
            held[0].continue_()
        page.wait_for_function(READY_JS)
        self.assertEqual(self.fight.log_exclusions.get().reason, "bad clock")
        # The log's exclusion starts another rebuild. Don't leave the page asking while the next test starts.
        with page.expect_navigation():
            self.set_built(True)
        page.wait_for_function(READY_JS)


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


# Holds every upload back until openGate() is called, and notes which files were sent and how many were read.
GATE_JS = """
    window.sent = [];
    window.reads = 0;
    const gate = new Promise((open) => { window.openGate = open; });
    const send = window.fetch;
    window.fetch = async (url, options) => {
        if (options && options.method === "POST") {
            window.sent.push(options.body.get("file").name);
            await gate;
        }
        return send(url, options);
    };
    ["text", "arrayBuffer"].forEach((name) => {
        const read = Blob.prototype[name];
        Blob.prototype[name] = function () {
            window.reads += 1;
            return read.call(this);
        };
    });
"""

COUNTS_JS = """(expected) => Object.entries(expected).every(([name, n]) => window.fightlogUpload.counts[name] === n)"""
LOOKED_AT_JS = """(n) => {
    const c = window.fightlogUpload.counts;
    return c.seen === n && c.sent + c.skipped === n;
}"""


class UploadPageTest(BrowserTestCase):
    """The upload page (upload.js). Uploads are never committed here, so a log stays pending until a test processes it."""

    @classmethod
    def setUpTestData(cls):
        cls.user = fleet_owner(permissions=ALL_PERMS)

    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.asked = []  # the requests for the status of logs
        self.answered = 0
        self.page.on("request", lambda r: self.asked.append(r.url) if self.is_status(r) else None)
        for event in ("requestfinished", "requestfailed"):
            self.page.on(event, self.count_answer)

    @staticmethod
    def is_status(request):
        return request.method == "GET" and "/api/logs/" in request.url

    def count_answer(self, request):
        self.answered += self.is_status(request)

    @staticmethod
    def fixture_lines(text: str) -> list[str]:
        return [line for line in fixture_bytes(FIVE_LOGS[0]).decode().split("\r\n") if text in line]

    def write_log(self, name: str, lines=None, minutes_ago: int = 5) -> Path:
        """A gamelog with 40 real damage lines and a miss, or with the given lines."""
        if lines is None:
            lines = [*self.fixture_lines(">to</font>")[:40], self.fixture_lines(" misses ")[0]]
        pilot = re.search(r"_9000000(\d)", name)
        listener = f"  Listener: Pilot 00{pilot[1] if pilot else 1}"
        header = ["-" * 60, "  Gamelog", listener, "  Session Started: 2026.10.25 19:51:45", "-" * 60]
        path = self.folder / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes("\r\n".join([*header, *lines, ""]).encode())
        then = time.time() - minutes_ago * 60
        os.utime(path, (then, then))
        return path

    def write_logs(self, count: int) -> list[Path]:
        return [self.write_log(f"20261025_195145_9000000{n}.txt") for n in range(1, count + 1)]

    def play_on(self, path: Path):
        """Write to a log as a running game does."""
        with path.open("ab") as file:
            file.write(b"[ 2026.10.25 22:00:00 ] (notify) Still playing\r\n")

    def open_upload(self, date: str = "2026-10-25"):
        self.page.goto(self.live_server_url + reverse("fightlog:upload"))
        self.page.fill("#from", date)
        self.page.fill("#to", date)

    def open_with_stopped_clock(self):
        self.page.clock.install()
        self.open_upload()
        self.page.clock.pause_at(time.time() + 3600)

    def tick(self, seconds: float):
        """Let time pass on the page, up to one round of requests, and wait for their answers."""
        self.page.clock.fast_forward(int(seconds * 1000))
        self.page.wait_for_timeout(100)
        while self.answered < len(self.asked):
            self.page.wait_for_timeout(10)
        self.page.wait_for_timeout(50)

    def pick(self, *paths, selector: str = "#file-input"):
        """Choose files as in the browser's dialog. set_input_files sends a change event even if nothing changed."""
        cdp = self.page.context.new_cdp_session(self.page)
        root = cdp.send("DOM.getDocument")["root"]["nodeId"]
        node = cdp.send("DOM.querySelector", {"nodeId": root, "selector": selector})["nodeId"]
        cdp.send("DOM.setFileInputFiles", {"nodeId": node, "files": [str(path) for path in paths]})
        cdp.detach()

    def drop(self, *paths):
        """Drop files or folders from outside the browser."""
        box = self.page.locator("#dropzone").bounding_box()
        spot = {"x": box["x"] + box["width"] / 2, "y": box["y"] + 10}
        data = {"items": [], "files": [str(path) for path in paths], "dragOperationsMask": 1}
        cdp = self.page.context.new_cdp_session(self.page)
        for event in ("dragEnter", "dragOver", "drop"):
            cdp.send("Input.dispatchDragEvent", {"type": event, "data": data, **spot})
        cdp.detach()

    def wait_for_counts(self, **expected):
        self.page.wait_for_function(COUNTS_JS, arg=expected)

    def statuses(self) -> dict[str, str]:
        rows = self.page.locator("#upload-table tbody tr").all()
        return {Path(row.locator("td").nth(0).inner_text()).name: row.locator("td").nth(2).inner_text() for row in rows}

    def process(self, *logs, build: bool = True):
        with OneRequestAtATime.lock, offline():
            for log in logs:
                for fight_id in ingest.process_log(log):
                    if build:
                        rebuild_fight(fight_id)

    def expect_errors(self):
        """Forget the errors a test caused on purpose."""
        self.assertTrue(self.js_errors)
        self.js_errors.clear()
        self.failed_responses.clear()

    def test_a_log_with_only_damage_lines_is_english(self):
        tagged = self.fixture_lines(">to</font>")[:40]
        plain = [re.sub("<[^>]*>", "", line) for line in tagged]
        german = [line.replace(">to<", ">an<").replace("- Hits", "- Trifft") for line in tagged]
        files = [
            self.write_log("20261025_195145_90000001.txt", tagged),
            self.write_log("20261025_195145_90000006.txt", plain),
            self.write_log("20261025_195145_90000007.txt", german),
        ]
        self.open_upload()
        self.pick(*files)
        self.page.wait_for_function(LOOKED_AT_JS, arg=3)
        self.assertEqual(
            self.statuses(),
            {
                "20261025_195145_90000001.txt": "Queued for processing.",
                "20261025_195145_90000006.txt": "Queued for processing.",
                "20261025_195145_90000007.txt": "Skipped: not an English client log",
            },
        )
        self.assertEqual(
            sorted(self.page.locator("#upload-table tbody td:nth-child(2)").all_inner_texts()),
            ["Pilot 001", "Pilot 006", "Pilot 007"],
        )
        self.assertIn(
            "3 files looked at · 1 skipped: 1 was refused (see the list)", self.page.inner_text("#upload-summary")
        )

    def test_a_log_the_game_writes_to_while_it_is_sent(self):
        path = self.write_log("20261025_195145_90000001.txt")
        picked = path.read_bytes()
        self.page.add_init_script(GATE_JS)
        self.open_upload()
        self.pick(path)
        self.page.wait_for_function("window.sent.length === 1")
        self.play_on(path)
        self.page.evaluate("window.openGate()")
        self.page.wait_for_function("!document.querySelector('#upload-table').textContent.includes('Uploading')")
        self.assertEqual(self.statuses(), {path.name: "Queued for processing."})
        with OneRequestAtATime.lock:
            log = CombatLog.objects.get()
            self.assertEqual(log.raw_bytes(), picked)
            self.assertEqual(log.uploads.get().original_filename, path.name)

    def test_a_log_the_game_writes_to_before_its_turn(self):
        names = [f"20261025_195145_9000000{n}.txt" for n in range(1, 5)]
        files = [self.write_log(name, minutes_ago=ago) for name, ago in zip(names, (30, 40, 10, 20))]
        self.page.add_init_script(GATE_JS)
        self.open_upload()
        self.pick(*files)
        self.page.wait_for_function("window.sent.length === 2")
        self.play_on(files[1])
        # The latest two first, in either order, and the others aren't read before their turn.
        self.assertCountEqual(self.page.evaluate("window.sent"), names[2:])
        self.assertEqual(self.page.evaluate("window.reads"), 2)
        self.assertIn("4 files looked at · 0 skipped · 2 waiting", self.page.inner_text("#upload-summary"))
        self.page.evaluate("window.openGate()")
        self.page.wait_for_function(
            "(n) => document.querySelectorAll('#upload-table tbody tr').length === n"
            " && !document.querySelector('#upload-table').textContent.includes('Uploading')",
            arg=4,
        )
        statuses = self.statuses()
        problem = statuses.pop(names[1])
        self.assertEqual(set(statuses.values()), {"Queued for processing."})
        self.assertIn("this file changed after you picked it (is the game still running?). Pick it again.", problem)
        self.assertIn("3 uploaded · 1 failed", self.page.inner_text("#upload-summary"))
        self.pick(files[1])
        self.wait_for_counts(sent=4)
        self.assertEqual(self.page.evaluate("window.sent.slice(2)"), names[:2])

    def test_an_upload_the_server_never_gets(self):
        path = self.write_log("20261025_195145_90000001.txt")
        self.open_upload()
        self.page.route("**/api/logs/", lambda route: route.abort())
        self.pick(path)
        self.page.wait_for_selector("#upload-table .text-danger")
        self.assertEqual(
            self.statuses(), {path.name: "Upload failed: the server couldn't be reached. Pick the file again."}
        )
        self.expect_errors()
        # An error page instead of an answer.
        self.page.unroute("**/api/logs/")
        answers = ["<h1>Bad Gateway</h1>", '{"error": "bad gateway"}', "null"]
        self.page.route("**/api/logs/", lambda route: route.fulfill(status=502, body=answers.pop(0)))
        for failed in (2, 3, 4):
            self.pick(path)
            self.wait_for_counts(failed=failed)
            self.assertIn(f"0 uploaded · {failed} failed", self.page.inner_text("#upload-summary"))
            self.assertRegex(
                self.page.inner_text("#upload-table tbody tr:first-child"),
                r"Upload failed: HTTP 502\. .* pick the file again",
            )
            self.expect_errors()
        self.page.unroute("**/api/logs/")
        self.pick(path)
        self.page.wait_for_selector("#upload-table >> text=Queued for processing.")

    def test_a_file_outside_the_dates_can_be_picked_again(self):
        path = self.write_log("logs/20261025_195145_90000001.txt")
        for selector, picked in (("#file-input", path), ("#folder-input", path.parent)):
            with self.subTest(selector):
                self.open_upload("2026-10-26")
                self.pick(picked, selector=selector)
                self.wait_for_counts(seen=1)
                self.assertIn(
                    "1 file looked at · 1 skipped: 1 was outside the chosen dates · 0 uploaded",
                    self.page.inner_text("#upload-summary"),
                )
                self.assertEqual(
                    self.page.inner_text("#upload-hint"),
                    "1 file is outside the chosen dates. To upload it, widen the dates and pick it again.",
                )
                self.page.click("[data-days='0']")
                self.pick(picked, selector=selector)
                self.wait_for_counts(seen=2, sent=1)
                self.assertIn("2 files looked at", self.page.inner_text("#upload-summary"))
                self.assertTrue(self.page.is_hidden("#upload-hint"))

    def test_a_dropped_folder(self):
        no_combat = ["[ 2026.10.25 20:00:00 ] (notify) Nothing happened"]
        good = [
            self.write_log("Gamelogs/20261025_195145_90000001.txt"),
            self.write_log("Gamelogs/old/20261025_195145_90000006.txt"),
        ]
        self.write_log("Gamelogs/20261001_195145_90000001.txt")
        self.write_log("Gamelogs/old/20261002_195145_90000001.txt")
        self.write_log("Gamelogs/20261025_195146_90000001.txt", no_combat)
        self.write_log("Gamelogs/notes.doc")
        # Its date is in the file, not in its name.
        single = self.write_log("mine.txt")
        self.open_upload()
        self.drop(self.folder / "Gamelogs", single)
        self.page.wait_for_function(LOOKED_AT_JS, arg=7)
        self.assertEqual(
            self.page.inner_text("#upload-summary"),
            "7 files looked at · 4 skipped: 2 were outside the chosen dates, "
            "2 have no combat lines or aren't gamelogs · 3 uploaded · 0 processed",
        )
        self.assertEqual(
            self.page.inner_text("#upload-hint"),
            "2 files are outside the chosen dates. To upload them, widen the dates and pick them again.",
        )
        self.assertEqual(set(self.statuses()), {path.name for path in (*good, single)})

    def test_dropped_files_that_cannot_be_read(self):
        self.open_upload()
        self.page.evaluate(UNREADABLE_JS)
        self.drop(self.write_log("Gamelogs/20261025_195145_90000001.txt"))
        self.page.wait_for_function("() => document.querySelectorAll('#upload-table tbody tr').length === 2")
        self.assertEqual(
            self.statuses(),
            {
                "20261025_195145_90000001.txt": "Upload failed: this file couldn't be read. Pick it again.",
                "locked": "This folder couldn't be read to the end. Pick it again.",
            },
        )

    def test_waiting_logs_share_their_requests(self):
        self.open_with_stopped_clock()
        self.pick(*self.write_logs(5))
        self.wait_for_counts(sent=5)
        for _ in range(30):
            self.tick(2)
        # One log alone used to ask 30 times.
        self.assertLess(len(self.asked), 10)
        # A new log is asked for soon, however long the others have been waiting.
        before = len(self.asked)
        self.pick(self.write_log("20261025_195145_90000009.txt"))
        self.wait_for_counts(sent=6)
        self.tick(2)
        self.assertEqual(len(self.asked), before + 1)

        logs = list(CombatLog.objects.order_by("pk"))
        self.process(*logs[:1], build=False)
        self.tick(30)
        self.assertIn("(building…)", self.page.inner_text("#upload-table"))
        self.assertIn("0 processed", self.page.inner_text("#upload-summary"))
        self.process(*logs)
        self.tick(2)
        self.assertEqual(set(self.statuses().values()), {"Parsed"})
        self.assertNotIn("building", self.page.inner_text("#upload-table"))
        for row in self.page.locator("#upload-table tbody tr").all():
            self.assertEqual(row.locator("a[href*='/fight/']").count(), Fight.objects.count())
        self.assertIn("6 processed", self.page.inner_text("#upload-summary"))
        done = len(self.asked)
        for _ in range(3):
            self.tick(30)
        self.assertEqual(len(self.asked), done)

    def test_a_log_that_is_never_done(self):
        self.open_with_stopped_clock()
        path = self.write_log("20261025_195145_90000001.txt")
        self.pick(path)
        self.wait_for_counts(sent=1)
        minutes = 0
        while minutes < 30 and self.statuses()[path.name] == "Queued for processing.":
            self.tick(30)
            minutes += 0.5
        self.assertEqual(self.statuses()[path.name], "Still processing, see My logs")
        self.assertTrue(15 <= minutes <= 20, minutes)
        link = self.page.locator("#upload-table a")
        self.assertEqual(link.get_attribute("href"), reverse("fightlog:my_logs"))
        given_up = len(self.asked)
        self.tick(30)
        self.assertEqual(len(self.asked), given_up)
        # Picking a file again starts over.
        self.pick(path)
        self.wait_for_counts(sent=2)
        self.process(CombatLog.objects.get())
        self.tick(2)
        self.assertEqual(self.page.locator("#upload-table .text-success").inner_text(), "Parsed")

    def test_requests_that_fail_and_logs_that_are_gone(self):
        self.open_with_stopped_clock()
        paths = self.write_logs(3)
        self.pick(*paths)
        self.wait_for_counts(sent=3)
        answers = [lambda route: route.fulfill(status=500, json={"logs": []}), lambda route: route.abort()]
        self.page.route("**/api/logs/*/*", lambda route: answers.pop()(route) if answers else route.continue_())
        for _ in range(2):
            self.tick(30)
        self.assertEqual(answers, [])
        self.assertEqual(set(self.statuses().values()), {"Queued for processing."})
        self.expect_errors()

        logs = {log.listener_character_id: log for log in CombatLog.objects.all()}
        with OneRequestAtATime.lock:
            curation.delete_log(logs[90000002], self.user)
        self.process(logs[90000001], logs[90000003])
        self.tick(30)
        self.assertEqual([self.statuses()[path.name] for path in paths], ["Parsed", "This log was deleted", "Parsed"])
        done = len(self.asked)
        self.tick(30)
        self.assertEqual(len(self.asked), done)

    def test_more_logs_than_one_request_takes(self):
        with mock.patch("fightlog.views.upload.MAX_STATUS_LOGS", 2):
            self.open_with_stopped_clock()
            self.pick(*self.write_logs(5))
            self.wait_for_counts(sent=5)
            self.process(*CombatLog.objects.all())
            self.tick(2)
        self.assertEqual(set(self.statuses().values()), {"Parsed"})
        self.assertEqual(len(self.asked), 3)
