"""Regression tests for the ShipStation sync + scrape fixes.

Run from the repo root:  python -m unittest discover -s tests -v

Part 1 covers pure logic that needs no browser:
 - parse_shipment_items quantity rules (bare-number drawer format, prices
   and long numbers are not quantities, the _QTY_TAIL fallback)
 - _store_done completion detection (busy text never completes; a fresh or
   changed stamp completes; an unchanged or missing stamp does not)
 - _identity_matches drawer identity (header order #, row id in the URL,
   mismatch, and two orders with identical items staying distinguishable)
 - classify_store_row, parse_updated, is_fresh

Part 2 drives the real production coroutines against fixture pages that
reproduce the ShipStation DOM observed during the live investigation:
 - the store-status hover menu, Update All, and sync completion under cap
 - the unreadable-menu grace period in sync_stores
 - Update All followed by grid reload churn (_wait_for_grid_reload)
 - ARIA drawer item-table quantity extraction and its precedence over
   innerText parsing (_read_item_rows / _lines_from_drawer)
 - eBay/INV skipping and combined-group expansion (scrape_store_orders)
 - two consecutive orders with identical item descriptions

Part 2 skips cleanly when Playwright or its Chromium build is unavailable.
No test touches a live ShipStation account; every page is local fixture
HTML built from the shipped selectors in tp_deck/locators.json.
"""

import asyncio
import json
import os
import sys
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from tp_deck import locators as locators_module
from tp_deck import shipstation
from tp_deck.shipstation import (
    _identity_matches,
    _QTY_TAIL,
    _store_done,
    classify_store_row,
    is_fresh,
    parse_footer_total,
    parse_shipment_items,
    parse_updated,
)


def _locators() -> dict[str, str]:
    """The shipped selectors, merged read-only over the code defaults.

    load_locators() may rewrite locators.json / settings.json, so the tests
    never call it; they merge DEFAULTS with a plain read of the JSON file.
    """
    merged = dict(locators_module.DEFAULTS)
    path = REPO / "tp_deck" / "locators.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if isinstance(data, dict):
        merged.update({k: str(v) for k, v in data.items() if v})
    return merged


LOCS = _locators()

NOW = datetime(2026, 12, 16, 10, 0, 0)
FRESH_STAMP = "Last updated 12/16/2026 9:59 AM"
STALE_OLD = "Last updated 12/15/2026 9:00 AM"
STALE_NEW = "Last updated 12/15/2026 9:45 AM"


def _stale_stamp() -> str:
    """A 'Last updated' stamp guaranteed older than the freshness window."""
    return (datetime.now() - timedelta(days=1)).strftime("%m/%d/%Y %I:%M %p")


# ---------------------------------------------------------------------------
# Part 1 — pure logic, no browser
# ---------------------------------------------------------------------------


class QuantityParsingTests(unittest.TestCase):
    """parse_shipment_items and the _QTY_TAIL fallback."""

    def test_bare_number_quantity_after_sku(self):
        # The current drawer format prints the quantity as a bare number.
        self.assertEqual(
            parse_shipment_items("SKU: 85097 2 $21.90"),
            [("85097", 2, False)],
        )

    def test_labeled_quantity_wins(self):
        self.assertEqual(
            parse_shipment_items("SKU: ABC-1 Qty: 3"), [("ABC-1", 3, False)]
        )
        self.assertEqual(
            parse_shipment_items("SKU: ABC-1 Quantity: 4"), [("ABC-1", 4, False)]
        )

    def test_price_is_not_a_quantity(self):
        # A price alone must not be read as a quantity; the line is kept
        # with an assumed quantity of 1.
        self.assertEqual(
            parse_shipment_items("SKU: 85097 $21.90"), [("85097", 1, True)]
        )

    def test_decimal_number_is_not_a_quantity(self):
        # '22.90' is a price, not quantity 22: the lookahead in _QTY_TAIL
        # rejects values followed by a digit, dot or comma.
        self.assertEqual(
            parse_shipment_items("SKU: 85097 22.90"), [("85097", 1, True)]
        )

    def test_long_number_is_not_a_quantity(self):
        # Seven or more digits (a tracking number) is not a quantity.
        self.assertEqual(
            parse_shipment_items("SKU: 85097 1234567"), [("85097", 1, True)]
        )

    def test_qty_tail_fallback_directly(self):
        self.assertIsNotNone(_QTY_TAIL.match(" 2 $21.90"))
        self.assertEqual(_QTY_TAIL.match(" 2 $21.90").group(1), "2")
        self.assertIsNone(_QTY_TAIL.match(" $21.90"))
        self.assertIsNone(_QTY_TAIL.match(" 22.90"))
        self.assertIsNone(_QTY_TAIL.match(" 1234567"))

    def test_multiple_sku_lines(self):
        text = (
            "Tracking 1Z999\nSKU: 85097 2 $21.90\nSKU: B-2 Qty: 1\n"
            "Shipped via UPS"
        )
        self.assertEqual(
            parse_shipment_items(text),
            [("85097", 2, False), ("B-2", 1, False)],
        )

    def test_missing_or_malformed_is_safe(self):
        self.assertEqual(parse_shipment_items(""), [])
        self.assertEqual(parse_shipment_items("no skus here"), [])
        # 'SKU:' with nothing after it does not match and is skipped.
        self.assertEqual(parse_shipment_items("SKU:"), [])

    def test_trailing_punctuation_is_stripped(self):
        self.assertEqual(
            parse_shipment_items("SKU: ABC-123, $5.00"), [("ABC-123", 1, True)]
        )

    def test_lowercase_label_and_zero_quantity(self):
        self.assertEqual(
            parse_shipment_items("sku: x 3"), [("x", 3, False)]
        )
        # A labeled zero clamps to one rather than dropping the line.
        self.assertEqual(
            parse_shipment_items("SKU: X Qty: 0"), [("X", 1, False)]
        )


class StoreDoneTests(unittest.TestCase):
    """_store_done completion detection."""

    def test_busy_status_never_completes(self):
        busy_variants = [
            "Importing orders… Last updated 12/16/2026 9:59 AM",
            "Updating store info. Last updated 12/16/2026 9:59 AM",
            "Syncing… Last updated 12/16/2026 9:59 AM",
            "Refreshing list Last updated 12/16/2026 9:59 AM",
            "Queued for update. Last updated 12/16/2026 9:59 AM",
            "In progress… Last updated 12/16/2026 9:59 AM",
            "Running in background Last updated 12/16/2026 9:59 AM",
        ]
        for text in busy_variants:
            with self.subTest(text=text):
                # Busy wins even when the stamp itself is fresh.
                self.assertFalse(_store_done(text, None, NOW))

    def test_fresh_stamp_completes(self):
        self.assertTrue(_store_done(FRESH_STAMP, parse_updated(STALE_OLD), NOW))

    def test_changed_but_stale_stamp_completes(self):
        # The stamp moved but is still older than the freshness window:
        # the move itself proves the sync ran.
        previous = parse_updated(STALE_OLD)
        self.assertIsNotNone(previous)
        self.assertTrue(_store_done(STALE_NEW, previous, NOW))

    def test_unchanged_stale_stamp_does_not_complete(self):
        text = STALE_OLD
        self.assertFalse(_store_done(text, parse_updated(text), NOW))

    def test_missing_stamp_does_not_complete(self):
        self.assertFalse(_store_done("Store status OK", None, NOW))
        # A stamp the parser cannot read is treated as missing.
        self.assertFalse(
            _store_done("Last updated 13/45/2026 99:99 AM", None, NOW)
        )

    def test_previous_missing_but_fresh_completes(self):
        # First poll after the menu opens: no previous stamp, fresh text.
        self.assertTrue(_store_done(FRESH_STAMP, None, NOW))


class DrawerIdentityTests(unittest.TestCase):
    """_identity_matches proves which order a drawer is showing."""

    def test_header_order_number_matches(self):
        self.assertTrue(
            _identity_matches("Store: Order # 12345 shipped", "", "12345", "")
        )

    def test_row_id_in_url_matches(self):
        self.assertTrue(
            _identity_matches(
                "", "https://shipstation.com/app/order/9?x=ROWID99", "", "ROWID99"
            )
        )

    def test_mismatched_identity_is_rejected(self):
        self.assertFalse(
            _identity_matches("Store: Order # 999", "", "12345", "ROWID1")
        )

    def test_no_signals_is_not_a_match(self):
        # Nothing to compare against: identity cannot be proven.
        self.assertFalse(_identity_matches("", "", "", ""))
        self.assertFalse(_identity_matches("Order # 12345", "", "", ""))

    def test_header_match_is_case_insensitive(self):
        self.assertTrue(
            _identity_matches("store: ORDER # 12345", "", "12345", "")
        )

    def test_identical_items_stay_distinguishable(self):
        # Two orders listing the exact same items must not look alike:
        # identity comes from the header/URL, never from the item text.
        header_a = "Store: Order # 1001"
        header_b = "Store: Order # 1002"
        self.assertTrue(_identity_matches(header_a, "", "1001", ""))
        self.assertFalse(_identity_matches(header_a, "", "1002", ""))
        self.assertTrue(_identity_matches(header_b, "", "1002", ""))


class ClassificationTests(unittest.TestCase):
    """classify_store_row and the small parsing helpers."""

    def test_combined_group(self):
        self.assertEqual(classify_store_row("(Multiple)", "(2 Items)"), "combined")

    def test_ebay_orders_are_skipped(self):
        self.assertEqual(classify_store_row("12-34567-89012", "S-4307"), "skip")

    def test_management_orders_are_skipped(self):
        self.assertEqual(classify_store_row("INV2-42", "X-1"), "skip")
        self.assertEqual(classify_store_row("INV-1000", "X-1"), "skip")

    def test_multi_item_row(self):
        # A real order number whose SKU cell holds an item count.
        self.assertEqual(classify_store_row("1001", "(4 Items)"), "multi")

    def test_plain_store_row(self):
        self.assertEqual(classify_store_row("1001", "S-4307"), "store")

    def test_empty_or_parenthesised_order_is_skipped(self):
        self.assertEqual(classify_store_row("", "S-1"), "skip")
        self.assertEqual(classify_store_row("(weird)", "S-1"), "skip")

    def test_parse_footer_total(self):
        self.assertEqual(parse_footer_total("Viewing 1 - 5 of 12"), (5, 12))
        self.assertIsNone(parse_footer_total("no counts here"))


class TimestampTests(unittest.TestCase):
    """parse_updated / is_fresh."""

    def test_parse_updated_reads_the_stamp(self):
        parsed = parse_updated("Last updated 12/16/2026 9:59 AM")
        self.assertEqual(parsed, datetime(2026, 12, 16, 9, 59))

    def test_parse_updated_normalises_whitespace(self):
        parsed = parse_updated("last updated   12/16/2026   10:00 AM")
        self.assertEqual(parsed, datetime(2026, 12, 16, 10, 0))

    def test_parse_updated_invalid_returns_none(self):
        self.assertIsNone(parse_updated("Last updated 99/99/9999 99:99 AM"))
        self.assertIsNone(parse_updated("nothing here"))

    def test_is_fresh_window(self):
        self.assertTrue(is_fresh(NOW - timedelta(seconds=120), NOW))
        self.assertFalse(is_fresh(NOW - timedelta(seconds=121), NOW))
        # The window is absolute: a clock-skewed future stamp counts too.
        self.assertTrue(is_fresh(NOW + timedelta(seconds=30), NOW))


# ---------------------------------------------------------------------------
# Part 2 — Playwright fixture pages (skip cleanly without Chromium)
# ---------------------------------------------------------------------------


class _BrowserFixtureBase(unittest.IsolatedAsyncioTestCase):
    """Launches a private headless Chromium per test; skips when absent."""

    async def asyncSetUp(self):
        try:
            from playwright.async_api import async_playwright
        except Exception as exc:  # pragma: no cover - dependency missing
            self.skipTest(f"Playwright is not installed: {exc}")
        pw = None
        try:
            pw = await async_playwright().start()
            exe = pw.chromium.executable_path
            if not os.path.exists(exe):
                raise RuntimeError(f"Chromium build missing at {exe}")
            self._browser = await pw.chromium.launch(headless=True)
        except Exception as exc:
            if pw is not None:
                try:
                    pw.stop()
                except Exception:
                    pass
            self.skipTest(f"Chromium unavailable: {exc}")
        self._pw = pw
        self.page = await self._browser.new_page()
        self.page.set_default_timeout(10000)

    async def asyncTearDown(self):
        for closer in (
            lambda: self.page.close(),
            lambda: self._browser.close(),
            lambda: self._pw.stop(),
        ):
            try:
                result = closer()
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                pass

    async def _rows(self):
        return await shipstation._grid_rows(self.page)


# --- fixture builders -------------------------------------------------------

_FMT_JS = """
function fmt(d) {
  var h = d.getHours();
  var ap = h >= 12 ? 'PM' : 'AM';
  h = h % 12; if (h === 0) h = 12;
  return (d.getMonth() + 1) + '/' + d.getDate() + '/' + d.getFullYear()
    + ' ' + h + ':' + ('0' + d.getMinutes()).slice(-2) + ' ' + ap;
}
var YESTERDAY = fmt(new Date(Date.now() - 86400000));
"""


def _cell(row_id: str, column: str, inner: str = "", cls: str = "") -> str:
    cls_attr = f' class="{cls}"' if cls else ""
    return (
        f'<div data-row-id="{row_id}" data-column="{column}"{cls_attr}>'
        f"{inner}</div>"
    )


def _sync_fixture(busy_forever: bool = False, with_stores: bool = True) -> str:
    """Store-status menu + Update All + a grid whose reload button churns."""
    stores_html = ""
    if with_stores:
        stores_html = (
            '<div class="store-container">'
            '<div class="store-name-a">eBay</div>'
            '<div class="status-message" id="st-ebay"></div>'
            "</div>"
            '<div class="store-container">'
            '<div class="store-name-b">Amazon</div>'
            '<div class="status-message" id="st-amz"></div>'
            "</div>"
        )
    busy_js = "true" if busy_forever else "false"
    return (
        "<!doctype html><html><body>"
        '<div title="Store Status" id="trigger">Store Status</div>'
        '<div class="store-menu" id="menu" style="display:none">'
        + stores_html
        + '<button class="update-all-btn" onclick="doUpdateAll()">'
        "Update All</button></div>"
        '<div class="grid-header"><div class="view-details-container">'
        '<button id="reload" onclick="churnGrid()">Refresh</button>'
        "</div></div>"
        '<div id="grid">'
        + _cell("old1", "order-number", "<button>1001</button>")
        + _cell("old2", "order-number", "<button>1002</button>")
        + "</div>"
        "<script>"
        + _FMT_JS
        + "document.getElementById('trigger').addEventListener('mouseenter',"
        " function() { document.getElementById('menu').style.display = 'block'; });"
        "function setStatus(id, text) {"
        " document.getElementById(id).textContent = text; }"
        "function doUpdateAll() {"
        " setStatus('st-ebay', 'Importing orders… Last updated ' + YESTERDAY);"
        " setStatus('st-amz', 'Syncing in background. Last updated '"
        " + YESTERDAY);"
        " setTimeout(function() {"
        f" if ({busy_js}) return;"
        " var now = fmt(new Date());"
        " setStatus('st-ebay', 'Last updated ' + now);"
        " setStatus('st-amz', 'Last updated ' + now);"
        " }, 900); }"
        "function churnGrid() {"
        " var a = document.querySelector('[data-row-id=\"old1\"]');"
        " if (a) a.remove();"
        " var b = document.querySelector('[data-row-id=\"old2\"]');"
        " if (b) b.remove();"
        " setTimeout(function() {"
        "   var html = '<div data-row-id=\"new1\" data-column=\"order-number\">'"
        "     + '<button>2001</button></div>'"
        "     + '<div data-row-id=\"new2\" data-column=\"order-number\">'"
        "     + '<button>2002</button></div>';"
        "   document.getElementById('grid').insertAdjacentHTML('beforeend', html);"
        " }, 350); }"
        # Seed the stale stamps once the page loads. Both are guarded:
        # the unreadable-menu fixture renders no store containers at all.
        "if (document.getElementById('st-ebay'))"
        " setStatus('st-ebay', 'Last updated ' + YESTERDAY);"
        "if (document.getElementById('st-amz'))"
        " setStatus('st-amz', 'Last updated ' + YESTERDAY);"
        "</script></body></html>"
    )


def _aria_rows(pairs) -> str:
    """ARIA item-table rows: (sku cell text, quantity cell text)."""
    return "".join(
        f'<div role="row">'
        f'<span role="cell" class="item-sku">{sku}</span>'
        f'<span role="cell" class="quantity-text">{qty}</span>'
        f"</div>"
        for sku, qty in pairs
    )


def _drawer_page(items_html: str, stray_text: str = "", orders=("1001",),
                 buyers=("Ann",)) -> str:
    """A grid of order buttons plus a drawer that opens per order.

    Every order shows the SAME item markup; only the drawer header (set
    from the clicked row's order number) and the recipient differ — the
    situation the identity fix exists for.
    """
    grid = "".join(
        _cell(rid, "order-number", f'<button onclick="openDrawer(\'{oid}\')">{oid}</button>')
        + _cell(rid, "item-sku", "(2 Items)")
        + _cell(rid, "recipient",
                f'<span class="recipient-name">{buyers[i % len(buyers)]}</span>')
        for i, (rid, oid) in enumerate(
            zip([f"R{j}" for j in range(len(orders))], orders)
        )
    )
    script = (
        "function openDrawer(n) {"
        " document.getElementById('dheader').textContent ="
        "   'Store: Order # ' + n;"
        " document.getElementById('drawer').style.display = 'block'; }"
        "function closeDrawer() {"
        " document.getElementById('drawer').style.display = 'none'; }"
    )
    return (
        "<!doctype html><html><body>"
        '<div class="count-container">Viewing 1 - '
        + str(len(orders)) + " of " + str(len(orders)) + "</div>"
        '<div id="grid">' + grid + "</div>"
        '<div class="drawer-container" id="drawer"'
        ' style="display:none;width:500px;height:400px">'
        '<div class="drawer-header" id="dheader"></div>'
        '<div class="shipment-items-section-content" role="table" id="ditems">'
        + stray_text + items_html + "</div>"
        '<button aria-label="Close" onclick="closeDrawer()">x</button>'
        "</div>"
        "<script>" + script + "</script></body></html>"
    )


class SyncCompletionBrowserTests(_BrowserFixtureBase):
    """sync_stores against the hover-menu / Update All fixture."""

    async def test_healthy_page_completes_under_cap(self):
        await self.page.set_content(_sync_fixture())
        progress: list[tuple[int, int, str]] = []

        async def note(done, total, pending):
            progress.append((done, total, pending))

        started = time.monotonic()
        with mock.patch.object(shipstation, "_SYNC_CAP_SECONDS", 20):
            await shipstation.sync_stores(self.page, LOCS, on_store=note)
        elapsed = time.monotonic() - started

        self.assertTrue(progress, "sync progress was never reported")
        done, total, pending = progress[-1]
        self.assertEqual(total, 2)
        self.assertEqual(done, total, f"sync did not finish: {pending}")
        self.assertEqual(pending, "")
        self.assertLess(elapsed, 15)
        # The reload churn ran and the grid settled on the new rows.
        ids = {row["id"] for row in await self._rows()}
        self.assertEqual(ids, {"new1", "new2"})

    async def test_busy_status_never_reports_done_and_cap_exits(self):
        await self.page.set_content(_sync_fixture(busy_forever=True))
        progress: list[tuple[int, int, str]] = []

        async def note(done, total, pending):
            progress.append((done, total, pending))

        started = time.monotonic()
        with mock.patch.object(shipstation, "_SYNC_CAP_SECONDS", 3):
            await shipstation.sync_stores(self.page, LOCS, on_store=note)
        elapsed = time.monotonic() - started

        self.assertTrue(progress)
        for done, total, pending in progress:
            self.assertEqual(done, 0, "busy stores were counted as done")
            # Only the first still-pending store is named per poll.
            self.assertIn("eBay", pending)
        # The cap ended the loop instead of hanging until the real 180 s.
        self.assertLess(elapsed, 12)

    async def test_unreadable_menu_waits_out_the_grace_period(self):
        # No store containers at all: the menu never rendered. sync_stores
        # must give the list a grace period to appear instead of breaking
        # out on the first empty read (0 >= 0 would end the loop at once).
        await self.page.set_content(_sync_fixture(with_stores=False))
        progress: list[tuple[int, int, str]] = []

        async def note(done, total, pending):
            progress.append((done, total, pending))

        started = time.monotonic()
        with mock.patch.object(shipstation, "_SYNC_CAP_SECONDS", 15), \
                mock.patch.object(shipstation, "_STORE_READ_GRACE_SECONDS", 1.0):
            await shipstation.sync_stores(self.page, LOCS, on_store=note)
        elapsed = time.monotonic() - started

        # An unreadable menu produces no progress reports at all: the loop
        # waits out the grace window instead of reporting a phantom 0-of-0.
        self.assertEqual(progress, [])
        # The grace period was actually waited out (patched to 1 s).
        self.assertGreaterEqual(elapsed, 0.8)
        self.assertLess(elapsed, 10)


class GridReloadBrowserTests(_BrowserFixtureBase):
    """_wait_for_grid_reload waits for churn, then for stability."""

    async def test_churn_then_stability_is_detected(self):
        await self.page.set_content(_sync_fixture())
        before = {row["id"] for row in await self._rows()}
        self.assertEqual(before, {"old1", "old2"})
        await self.page.locator("#reload").click()
        settled = await shipstation._wait_for_grid_reload(
            self.page, before, timeout_s=10
        )
        self.assertTrue(settled)
        ids = {row["id"] for row in await self._rows()}
        self.assertEqual(ids, {"new1", "new2"})

    async def test_no_churn_reports_not_settled(self):
        html = (
            "<!doctype html><html><body>"
            '<div class="grid-header"><div class="view-details-container">'
            '<button id="reload">Refresh</button></div></div>'
            '<div id="grid">'
            + _cell("old1", "order-number", "<button>1001</button>")
            + "</div></body></html>"
        )
        await self.page.set_content(html)
        before = {row["id"] for row in await self._rows()}
        await self.page.locator("#reload").click()
        settled = await shipstation._wait_for_grid_reload(
            self.page, before, timeout_s=10
        )
        # The button does nothing: after the evidence window the wait gives
        # up rather than racing stale rows.
        self.assertFalse(settled)
        ids = {row["id"] for row in await self._rows()}
        self.assertEqual(ids, {"old1"})


class DrawerTableBrowserTests(_BrowserFixtureBase):
    """ARIA item-table extraction and its precedence over innerText."""

    async def test_read_item_rows_extracts_sku_and_quantity(self):
        html = (
            "<!doctype html><html><body>"
            '<div class="drawer-container">'
            '<div class="shipment-items-section-content" role="table">'
            + _aria_rows([("SKU: 85097", "3"), ("SKU: B-2", "1")])
            + "</div></div></body></html>"
        )
        await self.page.set_content(html)
        rows = await shipstation._read_item_rows(
            self.page, LOCS["shipstation_items"]
        )
        self.assertEqual(rows, [("85097", 3), ("B-2", 1)])

    async def test_dom_quantity_wins_over_bare_number_text(self):
        # innerText prints 'SKU: 85097 2 $21.90' (text parsing would read
        # qty 2) while the ARIA quantity cell says 5. The DOM wins.
        html = _drawer_page(
            _aria_rows([("SKU: 85097", "5")]),
            stray_text="SKU: 85097 2 $21.90 ",
        )
        await self.page.set_content(html)
        lines = await shipstation._lines_from_drawer(
            self.page,
            "R0",
            "1001",
            "Ann",
            "",
            LOCS["shipstation_items"],
            LOCS["shipstation_drawer"],
            LOCS["shipstation_item_sku"],
            LOCS["shipstation_quantity"],
        )
        self.assertEqual(lines, [("1001", "Ann", "85097", 5)])

    async def test_missing_quantity_cell_is_assumed_one(self):
        # The row carries a SKU cell but no quantity cell at all.
        html = _drawer_page(
            '<div role="row">'
            '<span role="cell" class="item-sku">SKU: C-3</span></div>',
        )
        await self.page.set_content(html)
        lines = await shipstation._lines_from_drawer(
            self.page,
            "R0",
            "1001",
            "Ann",
            "",
            LOCS["shipstation_items"],
            LOCS["shipstation_drawer"],
        )
        self.assertEqual(lines, [("1001", "Ann", "C-3", 1)])

    async def test_text_only_drawer_falls_back_to_parsing(self):
        # No ARIA table: the bare-number text parse supplies the quantity.
        html = _drawer_page("", stray_text="SKU: 85097 2 $21.90")
        await self.page.set_content(html)
        lines = await shipstation._lines_from_drawer(
            self.page,
            "R0",
            "1001",
            "Ann",
            "",
            LOCS["shipstation_items"],
            LOCS["shipstation_drawer"],
        )
        self.assertEqual(lines, [("1001", "Ann", "85097", 2)])

    async def test_missing_order_button_returns_none(self):
        html = "<!doctype html><html><body></body></html>"
        await self.page.set_content(html)
        lines = await shipstation._lines_from_drawer(
            self.page,
            "R0",
            "1001",
            "Ann",
            "S-1",
            LOCS["shipstation_items"],
            LOCS["shipstation_drawer"],
        )
        self.assertIsNone(lines)


class ScrapeStoreOrdersBrowserTests(_BrowserFixtureBase):
    """scrape_store_orders: skipping, combined groups, identical orders."""

    async def test_ebay_and_inv_rows_are_skipped_and_groups_expand(self):
        children = (
            _cell("C1", "order-number", "<button>555111</button>")
            + _cell("C1", "item-sku", "S-4307")
            + _cell("C1", "recipient",
                    '<span class="recipient-name">Bob</span>')
            + _cell("C2", "order-number",
                    "<button>12-34567-89012</button>")
            + _cell("C2", "item-sku", "S-9")
            + _cell("C2", "recipient",
                    '<span class="recipient-name">Ebay Buyer</span>')
            + _cell("C3", "order-number", "<button>INV2-42</button>")
            + _cell("C3", "item-sku", "X-1")
            + _cell("C3", "recipient",
                    '<span class="recipient-name">Inv</span>')
        )
        # Triple-quoted template with a token swap: json.dumps produces a
        # valid double-quoted JS string for the child-row markup.
        expand_js = """<script>
function expandGroup(id) {
  var cell = document.querySelector(
    '[data-row-id="' + id + '"][data-column="order-number"]'
  );
  if (cell && cell.className.indexOf('visible-') < 0) {
    cell.className += ' visible-expanded';
  }
  document.getElementById('grid').insertAdjacentHTML(
    'beforeend', __CHILDREN__);
}
</script></body></html>""".replace("__CHILDREN__", json.dumps(children))
        html = (
            "<!doctype html><html><body>"
            '<div class="count-container">Viewing 1 - 1 of 1</div>'
            '<div id="grid">'
            # The order-number cell carries the '(Multiple)' label and the
            # expandable-row marker; the expander lives in its own cell so
            # _GRID_JS still reads the label as the order text.
            + _cell("G1", "order-number", "(Multiple)",
                    cls="expandable-row")
            + _cell("G1", "expander",
                    "<button class=\"expander-button\" "
                    "onclick=\"expandGroup('G1')\">+</button>")
            + _cell("G1", "item-sku", "(3 Items)")
            + _cell("G1", "recipient",
                    '<span class="recipient-name">Multi</span>')
            + _cell("D1", "order-number", "<button>444222</button>")
            + _cell("D1", "item-sku", "H-64B")
            + _cell("D1", "recipient",
                    '<span class="recipient-name">Ann</span>')
            + "</div>"
            + expand_js
        )
        await self.page.set_content(html)
        notes: list[str] = []
        lines = await shipstation.scrape_store_orders(
            self.page, LOCS, need_qty=False, on_status=notes.append
        )
        self.assertEqual(
            set(lines),
            {("444222", "Ann", "H-64B", 1), ("555111", "Bob", "S-4307", 1)},
        )
        # eBay and INV rows never reach the pick list.
        skus = {line[2] for line in lines}
        self.assertNotIn("S-9", skus)
        self.assertNotIn("X-1", skus)
        self.assertIn("Reading combined order", notes)

    async def test_two_consecutive_identical_item_orders(self):
        # Both orders list the exact same items; only the drawer header and
        # row id differ. The second order must not be rejected as a stale
        # drawer showing the first order's items.
        html = _drawer_page(
            _aria_rows([("SKU: AAA", "2"), ("SKU: BBB", "1")]),
            orders=("1001", "1002"),
            buyers=("Ann", "Bob"),
        )
        await self.page.set_content(html)
        lines = await shipstation.scrape_store_orders(
            self.page, LOCS, need_qty=True
        )
        self.assertEqual(
            lines,
            [
                ("1001", "Ann", "AAA", 2),
                ("1001", "Ann", "BBB", 1),
                ("1002", "Bob", "AAA", 2),
                ("1002", "Bob", "BBB", 1),
            ],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
