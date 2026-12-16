"""Sync and scrape ShipStation awaiting-shipment store orders."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional

from playwright.async_api import Page

logger = logging.getLogger("tpdeck")

_UPDATED = re.compile(
    r"last updated\s+(\d{1,2}/\d{1,2}/\d{4}\s+\d{1,2}:\d{2}\s*[AP]M)",
    re.IGNORECASE,
)
_FOOTER = re.compile(
    r"Viewing\s+(\d+)\s*-\s*(\d+)\s+of\s+(\d+)",
    re.IGNORECASE,
)
_SKU = re.compile(r"SKU:\s*(\S+)", re.IGNORECASE)
_QTY = re.compile(r"(?:Qty|Quantity)\s*[:x]?\s*(\d+)", re.IGNORECASE)
# The current drawer prints quantity as a bare number right after the SKU
# token ("SKU: 85097 2 $21.90"); there is no "Qty:" label to match.
_QTY_TAIL = re.compile(r"\s+(\d{1,6})(?![\d.,])")
_FRESH_SECONDS = 120
_SYNC_CAP_SECONDS = 180
# How long the store menu may stay unreadable before giving up on sync
# confirmation. A healthy menu reads in well under a second; waiting out
# the full cap only stalls the cycle.
_STORE_READ_GRACE_SECONDS = 30
_ITEM_SKU_DEFAULT = '[class*="item-sku"]'
_QUANTITY_DEFAULT = '[class*="quantity-text"]'

StoreProgress = Callable[[int, int, str], Awaitable[None]]


_ITEM_COUNT = re.compile(r"^\(\s*\d+\s+items?\s*\)$", re.IGNORECASE)
_COMBINED = re.compile(r"^\(?\s*multiple\s*\)?$", re.IGNORECASE)
_EBAY_ORDER = re.compile(r"^\d{2}-\d{5}-\d{5}$")


def _label(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\u00a0", " ")).strip()


def is_item_count_label(text: str) -> bool:
    """True for grid text like '(2 Items)', which is not a SKU."""
    return _ITEM_COUNT.match(_label(text)) is not None


def is_combined_order(order_number: str) -> bool:
    """True for a combined-shipment summary row, not an order number."""
    return _COMBINED.match(_label(order_number)) is not None


def is_usable_sku(sku: str) -> bool:
    """False for blanks and ShipStation placeholders such as '(2 Items)'."""
    text = _label(sku)
    if not text or is_item_count_label(text):
        return False
    if text.casefold() in {"(multiple)", "multiple", "item sku"}:
        return False
    return True


def is_ebay_order_number(order_number: str) -> bool:
    """Seller Hub order ids look like 12-34567-89012. That scrape owns them."""
    return _EBAY_ORDER.match(_label(order_number)) is not None


def is_management_order(order_number: str) -> bool:
    """INV2 and INV- orders are custom and handled by management."""
    text = _label(order_number).upper()
    return text.startswith("INV2") or text.startswith("INV-")


def classify_store_row(order_number: str, sku: str) -> str:
    """combined, multi, store, or skip.

    combined: a '(Multiple)' shipment summary, often with SKU '(2 Items)'.
    multi: one order whose SKU cell is an item count, not a SKU. The SKUs
    are only in the order drawer.
    store: one non-eBay order with a real SKU in the grid.
    skip: an eBay order, or an INV2 or INV- order handled by management.
    """
    if is_combined_order(order_number):
        return "combined"
    text = _label(order_number)
    if (
        not text
        or text.startswith("(")
        or is_ebay_order_number(text)
        or is_management_order(text)
    ):
        return "skip"
    if not is_usable_sku(sku):
        return "multi"
    return "store"


def parse_updated(text: str) -> Optional[datetime]:
    match = _UPDATED.search(re.sub(r"\s+", " ", text or ""))
    if match is None:
        return None
    raw = re.sub(r"\s+", " ", match.group(1)).strip().upper()
    try:
        return datetime.strptime(raw, "%m/%d/%Y %I:%M %p")
    except ValueError:
        return None


def is_fresh(when: datetime, now: Optional[datetime] = None) -> bool:
    current = now or datetime.now()
    return abs((current - when).total_seconds()) <= _FRESH_SECONDS


def parse_shipment_items(text: str) -> list[tuple[str, int, bool]]:
    """Return (sku, qty, assumed) for each SKU: line in a drawer section."""
    found: list[tuple[str, int, bool]] = []
    parts = re.split(r"(?=SKU:\s*)", text or "", flags=re.IGNORECASE)
    for part in parts:
        match = _SKU.search(part)
        if match is None:
            continue
        sku = match.group(1).strip().rstrip(",.;")
        if not sku:
            continue
        qty_match = _QTY.search(part)
        if qty_match is not None:
            found.append((sku, max(1, int(qty_match.group(1))), False))
            continue
        # Current drawer layout: the quantity cell is a bare number after
        # the SKU token. A price ("$21.90") or nothing follows otherwise.
        tail = _QTY_TAIL.match(part[match.end():])
        if tail is None:
            found.append((sku, 1, True))
        else:
            found.append((sku, max(1, int(tail.group(1))), False))
    return found


def parse_footer_total(text: str) -> Optional[tuple[int, int]]:
    """Return (visible_end, total) from 'Viewing 1 - 5 of 5'."""
    match = _FOOTER.search(re.sub(r"\s+", " ", text or ""))
    if match is None:
        return None
    return int(match.group(2)), int(match.group(3))


_STORES_JS = """
() => {
    const stores = [...document.querySelectorAll('[class*="store-container"]')];
    return stores.map((el, index) => {
        const names = [...el.querySelectorAll('[class*="store-name-"]')]
            .map((node) => (node.innerText || '').replace(/\\s+/g, ' ').trim())
            .filter((text) => text && !/last updated/i.test(text));
        names.sort((a, b) => a.length - b.length);
        const status = el.querySelector('[class*="status-message"]');
        const text = status
            ? (status.innerText || '').replace(/\\s+/g, ' ').trim()
            : '';
        return { index, name: names[0] || ('Store ' + (index + 1)), text };
    });
}
"""

_GRID_JS = """
() => {
    const rows = new Map();
    for (const cell of document.querySelectorAll('[data-column][data-row-id]')) {
        const id = cell.getAttribute('data-row-id') || '';
        const column = cell.getAttribute('data-column') || '';
        if (!id) continue;
        let row = rows.get(id);
        if (!row) {
            row = { id, order: '', sku: '', buyer: '' };
            rows.set(id, row);
        }
        if (column === 'order-number') {
            const button = cell.querySelector('button');
            row.order = ((button && button.innerText) || cell.innerText || '')
                .replace(/\\s+/g, ' ').trim();
        } else if (column === 'item-sku') {
            row.sku = (cell.innerText || '').replace(/\\s+/g, ' ').trim();
        } else if (column === 'recipient') {
            const name = cell.querySelector('[class*="recipient-name"]');
            row.buyer = ((name && name.innerText) || '').replace(/\\s+/g, ' ').trim();
        }
    }
    return Array.from(rows.values());
}
"""


async def _read_stores(page: Page) -> list[dict[str, Any]]:
    try:
        snapshot = await page.evaluate(_STORES_JS)
    except Exception as exc:
        logger.info("ShipStation store list unreadable: %s", exc)
        return []
    return list(snapshot or [])


async def _click_update_all(page: Page, locators: dict[str, str]) -> bool:
    """Open the hover menu and click Update All without crossing the gap."""
    trigger = page.locator(locators["shipstation_store_status"]).first
    button = page.locator(locators["shipstation_update_all"]).first
    for _attempt in range(2):
        try:
            await trigger.hover(timeout=3000)
            await button.wait_for(state="visible", timeout=2000)
            await button.evaluate("el => el.click()")
            return True
        except Exception as exc:
            logger.info("Update All click attempt failed: %s", exc)
            await asyncio.sleep(0.2)
    return False


_BUSY_STATUS = re.compile(
    r"\b(importing|updating|syncing|refreshing|queued|in progress"
    r"|background)\b",
    re.IGNORECASE,
)


def _store_done(
    text: str,
    previous: Optional[datetime],
    now: datetime,
) -> bool:
    """A store is done when it is not still syncing and ShipStation touched
    its Last updated stamp.

    Two completion signals, either one suffices once no busy word remains:
    the stamp is recent (within _FRESH_SECONDS), or it changed since before
    Update All was clicked. Freshness alone is time-limited — a poll that
    stalls past the window would never see completion again and the sync
    would run to its full cap.
    """
    if _BUSY_STATUS.search(text or ""):
        return False
    updated = parse_updated(text)
    if updated is None:
        return False
    if is_fresh(updated, now):
        return True
    return previous is not None and updated != previous


_LOADING_JS = """() => {
    let count = 0;
    for (const el of document.querySelectorAll(
        '[class*=\"loading\"], [class*=\"spinner\"], [class*=\"skeleton\"]'
    )) {
        const style = getComputedStyle(el);
        const rect = el.getBoundingClientRect();
        if (
            style.display !== 'none'
            && style.visibility !== 'hidden'
            && rect.width > 0
            && rect.height > 0
        ) {
            count += 1;
        }
    }
    return count;
}"""


async def _grid_loader_count(page: Page) -> int:
    try:
        return int(await page.evaluate(_LOADING_JS) or 0)
    except Exception:
        return 0


async def _wait_for_grid_reload(
    page: Page,
    before_ids: frozenset[str],
    timeout_s: float = 15.0,
) -> bool:
    """Wait for the reload cycle to finish: rows clear, then come back stable.

    Waiting only for an order-number cell to be visible races the old rows:
    they still match while ShipStation unmounts them (live runs show rows
    clearing ~0.3 s after the click and returning ~1 s later), so a scrape
    that starts immediately can read the pre-reload grid. When no churn
    shows up within three seconds the click is treated as a no-op.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    evidence_deadline = loop.time() + 3.0
    started = False
    stable_ids: Optional[frozenset[str]] = None
    stable_since = 0.0
    while loop.time() < deadline:
        rows = await _grid_rows(page)
        ids = frozenset(row["id"] for row in rows if row["id"])
        spinners = await _grid_loader_count(page)
        if not started:
            if not ids or spinners > 0 or ids != before_ids:
                started = True
            elif loop.time() >= evidence_deadline:
                logger.info(
                    "ShipStation reload showed no grid churn; keeping %s row(s)",
                    len(ids),
                )
                return False
        else:
            if ids and spinners == 0:
                if stable_ids == ids and loop.time() - stable_since >= 0.6:
                    logger.info("ShipStation grid reloaded with %s row(s)", len(ids))
                    return True
                if stable_ids != ids:
                    stable_ids = ids
                    stable_since = loop.time()
            else:
                stable_ids = None
        await asyncio.sleep(0.25)
    logger.warning("ShipStation grid reload did not settle within %ss", timeout_s)
    return False


async def _read_item_rows(
    page: Page,
    items_selector: str,
    sku_selector: str = _ITEM_SKU_DEFAULT,
    qty_selector: str = _QUANTITY_DEFAULT,
) -> list[tuple[str, Optional[int]]]:
    """Read (sku, qty) pairs from the drawer's ARIA item table.

    The current drawer prints quantity as a bare number inside innerText,
    so text parsing cannot tell it apart from other digits; the table
    cells can ([role=row] rows with an [class*=item-sku] label and a
    [class*=quantity-text] value). An empty list means that layout is not
    present and callers fall back to parse_shipment_items.
    """
    js = """
([itemsSelector, skuSelector, qtySelector]) => {
    const out = [];
    for (const section of document.querySelectorAll(itemsSelector)) {
        for (const row of section.querySelectorAll('[role="row"]')) {
            if (!row.querySelector('[role="cell"]')) continue;
            const skuEl = row.querySelector(skuSelector);
            const source = skuEl || row;
            const text = (source.innerText || '').replace(/\\s+/g, ' ').trim();
            const match = text.match(/SKU:\\s*(\\S+)/i);
            if (!match) continue;
            let qty = null;
            const qtyEl = row.querySelector(qtySelector);
            if (qtyEl) {
                const digits = (qtyEl.innerText || '').replace(/[^0-9]/g, '');
                if (digits) qty = parseInt(digits, 10);
            }
            out.push({ sku: match[1], qty });
        }
    }
    return out;
}
"""
    try:
        snapshot = await page.evaluate(
            js, [items_selector, sku_selector, qty_selector]
        )
    except Exception as exc:
        logger.info("ShipStation item table unreadable: %s", exc)
        return []
    rows: list[tuple[str, Optional[int]]] = []
    for item in snapshot or []:
        if not isinstance(item, dict):
            continue
        sku = str(item.get("sku") or "").strip().rstrip(",.;")
        if not sku:
            continue
        qty = item.get("qty")
        rows.append((sku, int(qty) if isinstance(qty, int) and qty > 0 else None))
    return rows


async def _drawer_header(page: Page, drawer_selector: str) -> str:
    """The drawer's opening text, where '<store>: Order # <number>' lives."""
    try:
        text = await page.evaluate(
            """(selector) => {
                const drawer = document.querySelector(selector);
                return drawer
                    ? (drawer.innerText || '').replace(/\\s+/g, ' ').slice(0, 300)
                    : '';
            }""",
            drawer_selector,
        )
    except Exception:
        return ""
    return str(text or "")


def _identity_matches(
    header: str,
    url: str,
    expected_order: str,
    row_id: str,
) -> bool:
    """True when the open drawer provably belongs to the clicked order.

    The drawer header carries 'Order # <number>' and ShipStation ends the
    drawer URL with the grid row id. Either signal proves which order is
    open even when two orders list identical items, which text-diffing
    against the previous order cannot tell apart.
    """
    order = (expected_order or "").strip()
    if order and re.search(
        r"Order\s*#\s*" + re.escape(order), header or "", re.IGNORECASE
    ):
        return True
    if row_id and row_id in (url or ""):
        return True
    return False


async def sync_stores(
    page: Page,
    locators: dict[str, str],
    on_store: Optional[StoreProgress] = None,
) -> None:
    """Update All, wait for each store, then reload the awaiting-shipment grid.

    A store still syncing at three minutes is logged. The reload still runs.
    """
    drawer_selector = locators.get("shipstation_drawer") or "[class*='drawer-container']"
    await _dismiss_drawer(page, drawer_selector)
    trigger = page.locator(locators["shipstation_store_status"]).first
    try:
        await trigger.hover(timeout=3000)
        await page.locator(locators["shipstation_update_all"]).first.wait_for(
            state="visible",
            timeout=2000,
        )
    except Exception as exc:
        logger.info("Store status menu did not open: %s", exc)
    before = await _read_stores(page)
    previous = {
        str(item.get("name") or ""): parse_updated(str(item.get("text") or ""))
        for item in before
    }
    if not await _click_update_all(page, locators):
        logger.warning("Could not click ShipStation Update All; reloading the grid")
    else:
        deadline = asyncio.get_running_loop().time() + _SYNC_CAP_SECONDS
        unreadable_since: Optional[float] = None
        while True:
            await asyncio.sleep(0)
            try:
                await trigger.hover(timeout=1000)
            except Exception:
                pass
            now = datetime.now()
            stores = await _read_stores(page)
            if not stores:
                loop_now = asyncio.get_running_loop().time()
                if unreadable_since is None:
                    unreadable_since = loop_now
                elif (
                    loop_now - unreadable_since >= _STORE_READ_GRACE_SECONDS
                    or loop_now >= deadline
                ):
                    logger.warning(
                        "ShipStation store list was unreadable for %ss; "
                        "continuing without sync confirmation",
                        int(loop_now - unreadable_since),
                    )
                    break
                await asyncio.sleep(0.5)
                continue
            unreadable_since = None
            total = max(1, len(stores))
            done = 0
            pending = ""
            for item in stores:
                name = str(item.get("name") or "")
                text = str(item.get("text") or "")
                if _store_done(text, previous.get(name), now):
                    done += 1
                elif not pending:
                    pending = name or "a store"
            if on_store is not None:
                await on_store(done, total, pending)
            if done >= len(stores) and stores:
                break
            if asyncio.get_running_loop().time() >= deadline:
                stuck = [
                    str(item.get("name") or "a store")
                    for item in stores
                    if not _store_done(
                        str(item.get("text") or ""),
                        previous.get(str(item.get("name") or "")),
                        datetime.now(),
                    )
                ]
                logger.warning(
                    "ShipStation sync still running after %ss: %s",
                    _SYNC_CAP_SECONDS,
                    ", ".join(stuck) or "unknown store",
                )
                break
            await asyncio.sleep(0.5)

    await asyncio.sleep(0.5)
    selector = locators["shipstation_reload"]
    buttons = page.locator(selector)
    try:
        count = await buttons.count()
    except Exception as exc:
        count = 0
        logger.warning("ShipStation refresh button could not be counted: %s", exc)
    logger.info("ShipStation refresh buttons matched: %s (%s)", count, selector)
    if count != 1:
        logger.warning("Expected 1 ShipStation refresh button, found %s", count)
    before_ids = frozenset(row["id"] for row in await _grid_rows(page) if row["id"])
    clicked = False
    if count < 1:
        logger.warning("ShipStation reload was not clicked: button missing")
    else:
        try:
            button = buttons.first
            await button.wait_for(state="visible", timeout=5000)
            await button.evaluate("el => el.click()")
            clicked = True
        except Exception as exc:
            logger.warning("ShipStation reload was not clicked: %s", exc)
    if clicked:
        # Wait for the rows to actually churn instead of matching the old,
        # still-mounted grid and scraping pre-reload data.
        await _wait_for_grid_reload(page, before_ids)
    else:
        try:
            await page.locator('[data-column="order-number"]').first.wait_for(
                state="visible",
                timeout=15000,
            )
        except Exception:
            logger.info("ShipStation order rows were not visible after reload")
        await asyncio.sleep(0.75)


async def _grid_rows(page: Page) -> list[dict[str, str]]:
    try:
        snapshot = await page.evaluate(_GRID_JS)
    except Exception as exc:
        logger.info("ShipStation grid unreadable: %s", exc)
        return []
    rows: list[dict[str, str]] = []
    for item in snapshot or []:
        rows.append(
            {
                "id": str(item.get("id") or ""),
                "order": str(item.get("order") or "").strip(),
                "sku": str(item.get("sku") or "").strip(),
                "buyer": str(item.get("buyer") or "").strip(),
            }
        )
    return rows


async def _footer_counts(page: Page, footer_selector: str) -> Optional[tuple[int, int]]:
    footer = page.locator(footer_selector).first
    try:
        if await footer.count() == 0:
            return None
        text = await footer.inner_text()
    except Exception:
        return None
    return parse_footer_total(text)


async def _scroll_grid(page: Page) -> None:
    await page.evaluate(
        """() => {
            const cell = document.querySelector('[data-column="order-number"]');
            let node = cell ? cell.parentElement : null;
            while (node) {
                const style = getComputedStyle(node);
                if (
                    /(auto|scroll)/.test(style.overflowY)
                    && node.scrollHeight > node.clientHeight + 20
                ) {
                    node.scrollTop = node.scrollHeight;
                    return;
                }
                node = node.parentElement;
            }
        }"""
    )


async def _click_next_page(page: Page) -> bool:
    try:
        clicked = await page.evaluate(
            """() => {
                const footer = document.querySelector('[class*="paging-footer"]');
                if (!footer) return false;
                const button = [...footer.querySelectorAll('button')].find((el) => {
                    const label = (
                        el.getAttribute('aria-label') || el.innerText || ''
                    ).toLowerCase();
                    return label.includes('next') && !el.disabled;
                });
                if (!button) return false;
                button.click();
                return true;
            }"""
        )
    except Exception as exc:
        logger.info("ShipStation next page was not clicked: %s", exc)
        return False
    return bool(clicked)


async def _collect_grid(page: Page, footer_selector: str) -> list[dict[str, str]]:
    """Scroll, and follow next page when the footer total is larger than the rows."""
    collected: dict[str, dict[str, str]] = {}
    for _page_index in range(20):
        await _scroll_grid(page)
        await asyncio.sleep(0.2)
        for row in await _grid_rows(page):
            if row["id"]:
                collected[row["id"]] = row
        counts = await _footer_counts(page, footer_selector)
        if counts is None or len(collected) >= counts[1]:
            break
        if not await _click_next_page(page):
            logger.info(
                "ShipStation grid has %s of %s orders and no next page",
                len(collected),
                counts[1],
            )
            break
        try:
            await page.locator('[data-column="order-number"]').first.wait_for(
                state="visible",
                timeout=10000,
            )
        except Exception:
            break
        await asyncio.sleep(0.3)
    return list(collected.values())


async def _group_is_open(page: Page, row_id: str) -> bool:
    """True when a combined row is already expanded.

    ShipStation marks that grid row with a visible- or expanded- class.
    Clicking the expander again would collapse it.
    """
    try:
        opened = await page.evaluate(
            """(rowId) => {
                const cell = document.querySelector(
                    '[data-row-id="' + CSS.escape(rowId) + '"]'
                );
                let node = cell;
                while (node) {
                    const cls = String(node.className || '');
                    if (cls.includes('expandable')) {
                        return cls.includes('visible-') || cls.includes('expanded-');
                    }
                    node = node.parentElement;
                }
                return false;
            }""",
            row_id,
        )
    except Exception as exc:
        logger.info("ShipStation expand state unreadable for %s: %s", row_id, exc)
        return False
    return bool(opened)


async def _expand_row(page: Page, row_id: str) -> bool:
    """Open a combined row. The expander is a button-link, so match it by class."""
    if await _group_is_open(page, row_id):
        return False
    try:
        clicked = await page.evaluate(
            """(rowId) => {
                const cells = document.querySelectorAll(
                    '[data-row-id="' + CSS.escape(rowId) + '"]'
                );
                for (const cell of cells) {
                    for (const button of cell.querySelectorAll('button')) {
                        const label = (
                            button.getAttribute('aria-label') || ''
                        ).toLowerCase();
                        const cls = String(button.className || '');
                        if (
                            cls.includes('expander')
                            || cls.includes('expand')
                            || label.includes('expand')
                            || cls.includes('chevron')
                        ) {
                            button.click();
                            return true;
                        }
                    }
                }
                return false;
            }""",
            row_id,
        )
    except Exception as exc:
        logger.info("ShipStation expand failed for %s: %s", row_id, exc)
        return False
    return bool(clicked)


async def _has_order_button(page: Page, row_id: str) -> bool:
    button = page.locator(
        f'[data-column="order-number"][data-row-id="{row_id}"] button'
    )
    try:
        return await button.count() > 0
    except Exception:
        return False


async def _drawer_is_open(page: Page, drawer_selector: str) -> bool:
    try:
        opened = await page.evaluate(
            """(selector) => {
                const el = document.querySelector(selector);
                if (!el) return false;
                const style = getComputedStyle(el);
                const rect = el.getBoundingClientRect();
                return style.display !== 'none'
                    && style.visibility !== 'hidden'
                    && rect.width > 40
                    && rect.height > 40;
            }""",
            drawer_selector,
        )
    except Exception as exc:
        logger.info("ShipStation drawer state unreadable: %s", exc)
        return False
    return bool(opened)


async def _dismiss_drawer(page: Page, drawer_selector: str) -> None:
    """Close a drawer left open by the previous order.

    A real mouse click cannot reach the order list while that drawer is up.
    The next order's SKUs are only inside its own drawer.
    """
    if not await _drawer_is_open(page, drawer_selector):
        return
    try:
        await page.keyboard.press("Escape")
    except Exception:
        pass
    deadline = asyncio.get_running_loop().time() + 3
    while await _drawer_is_open(page, drawer_selector):
        if asyncio.get_running_loop().time() >= deadline:
            logger.info("ShipStation drawer stayed open after close")
            break
        try:
            await page.evaluate(
                """(selector) => {
                    const drawer = document.querySelector(selector);
                    if (!drawer) return;
                    const button = [...drawer.querySelectorAll('button')].find((el) => {
                        const label = (
                            el.getAttribute('aria-label')
                            || el.getAttribute('title')
                            || ''
                        ).toLowerCase();
                        return label === 'close' || label.includes('close');
                    });
                    if (button) {
                        button.click();
                        return;
                    }
                    const backdrop = document.querySelector('[class*="drawer-background"]');
                    if (backdrop) backdrop.click();
                }""",
                drawer_selector,
            )
        except Exception:
            pass
        await asyncio.sleep(0.2)
    if "/order/" in (page.url or ""):
        try:
            await page.go_back(wait_until="domcontentloaded", timeout=15000)
        except Exception as exc:
            logger.info("Could not leave the ShipStation order: %s", exc)
    try:
        await page.locator('[data-column="order-number"]').first.wait_for(
            state="visible",
            timeout=10000,
        )
    except Exception:
        logger.info("ShipStation order list did not return after the drawer")


async def _read_item_text(
    page: Page,
    items_selector: str,
    drawer_selector: str,
) -> str:
    try:
        text = await page.evaluate(
            """({ items, drawer }) => {
                const section = document.querySelector(items);
                const panel = document.querySelector(drawer);
                const sectionText = section ? (section.innerText || '') : '';
                if (/SKU\\s*:/i.test(sectionText)) return sectionText;
                return panel ? (panel.innerText || '') : sectionText;
            }""",
            {"items": items_selector, "drawer": drawer_selector},
        )
    except Exception as exc:
        logger.info("ShipStation drawer text unreadable: %s", exc)
        return ""
    return str(text or "")


async def _expand_drawer_items(
    page: Page,
    items_selector: str,
    drawer_selector: str,
) -> None:
    try:
        await page.evaluate(
            """({ items, drawer }) => {
                const section = document.querySelector(items);
                const panel = document.querySelector(drawer);
                if (!panel) return;
                if (section && /SKU\\s*:/i.test(section.innerText || '')) return;
                const header = section ? section.previousElementSibling : null;
                if (header) {
                    header.click();
                    return;
                }
                const button = [...panel.querySelectorAll('button, [role="button"]')].find((el) => {
                    const label = (el.innerText || '').replace(/\\s+/g, ' ').trim();
                    return /\\bitems?\\b/i.test(label) && label.length < 40;
                });
                if (button) button.click();
            }""",
            {"items": items_selector, "drawer": drawer_selector},
        )
    except Exception as exc:
        logger.info("Could not expand ShipStation items: %s", exc)


async def _wait_for_item_text(
    page: Page,
    items_selector: str,
    drawer_selector: str,
    previous: str = "",
    expected_order: str = "",
    row_id: str = "",
) -> str:
    """Wait until the drawer shows SKU lines for the order that was clicked.

    Identity comes first: the drawer header carries 'Order # <number>' and
    the URL ends with the grid row id, so two orders listing identical
    items no longer look like a stale drawer. Text-diffing against the
    previous order remains the fallback when neither signal is present.
    """
    deadline = asyncio.get_running_loop().time() + 15
    expanded = False
    prior = previous.strip()
    while asyncio.get_running_loop().time() < deadline:
        text = await _read_item_text(page, items_selector, drawer_selector)
        if re.search(r"SKU\s*:", text, re.IGNORECASE):
            header = (
                await _drawer_header(page, drawer_selector)
                if expected_order or row_id
                else ""
            )
            if _identity_matches(header, page.url, expected_order, row_id):
                return text
            if text.strip() != prior:
                return text
        if not expanded:
            expanded = True
            await _expand_drawer_items(page, items_selector, drawer_selector)
        await asyncio.sleep(0.25)
    text = await _read_item_text(page, items_selector, drawer_selector)
    header = (
        await _drawer_header(page, drawer_selector)
        if expected_order or row_id
        else ""
    )
    if _identity_matches(header, page.url, expected_order, row_id):
        return text
    if text.strip() == prior:
        return ""
    return text


async def _open_items(
    page: Page,
    row_id: str,
    items_selector: str,
    drawer_selector: str,
    expected_order: str = "",
) -> str:
    """Open the order drawer and return its item text.

    The grid cell for a multi-item store order says '(4 Items)' and does
    not contain SKUs. Playwright's mouse click times out once a drawer is
    already open, because the drawer covers the order button. Close that
    drawer, then fire the button's own click.
    """
    await _dismiss_drawer(page, drawer_selector)
    previous = await _read_item_text(page, items_selector, drawer_selector)
    if not await _has_order_button(page, row_id):
        raise RuntimeError(f"store order {row_id} has no order button")
    try:
        await page.evaluate(
            """(rowId) => {
                const button = document.querySelector(
                    '[data-column="order-number"][data-row-id="'
                    + CSS.escape(rowId) + '"] button'
                );
                if (button) {
                    button.scrollIntoView({ block: 'center', inline: 'nearest' });
                }
            }""",
            row_id,
        )
    except Exception as exc:
        logger.info("Could not scroll store order %s into view: %s", row_id, exc)
    await asyncio.sleep(0.15)
    button = page.locator(
        f'[data-column="order-number"][data-row-id="{row_id}"] button'
    ).first
    await button.evaluate("el => el.click()")
    text = await _wait_for_item_text(
        page,
        items_selector,
        drawer_selector,
        previous,
        expected_order=expected_order,
        row_id=row_id,
    )
    if not re.search(r"SKU\s*:", text, re.IGNORECASE):
        raise RuntimeError("the order drawer did not list any SKUs")
    return text


async def _close_items(
    page: Page,
    items_selector: str,
    drawer_selector: str,
) -> None:
    del items_selector
    await _dismiss_drawer(page, drawer_selector)


async def _reveal_children(
    page: Page,
    row_id: str,
    seen: set[str],
) -> list[dict[str, str]]:
    """Expand a closed group and return rows that were not already collected."""
    if await _group_is_open(page, row_id):
        return []
    expanded = await _expand_row(page, row_id)
    if not expanded:
        return []
    await asyncio.sleep(0.3)
    found: list[dict[str, str]] = []
    for child in await _grid_rows(page):
        child_id = child["id"]
        if not child_id or child_id in seen:
            continue
        seen.add(child_id)
        found.append(child)
    return found


def _note(on_status: Optional[Callable[[str], None]], label: str) -> None:
    if on_status is not None:
        on_status(label)


async def _lines_from_drawer(
    page: Page,
    row_id: str,
    order_id: str,
    buyer: str,
    sku: str,
    items_selector: str,
    drawer_selector: str,
    item_sku_selector: str = _ITEM_SKU_DEFAULT,
    qty_selector: str = _QUANTITY_DEFAULT,
) -> Optional[list[tuple[str, str, str, int]]]:
    """Read every SKU from the order drawer. None means it did not open."""
    if not await _has_order_button(page, row_id):
        return None
    try:
        text = await _open_items(
            page, row_id, items_selector, drawer_selector, expected_order=order_id
        )
    except Exception as exc:
        logger.warning("Could not open store order %s: %s", order_id, exc)
        return None
    parsed = [
        item for item in parse_shipment_items(text) if is_usable_sku(item[0])
    ]
    chosen = parsed
    # The drawer's ARIA item table carries the real quantity; innerText
    # prints it as a bare number that text parsing cannot trust.
    table_rows = await _read_item_rows(
        page, items_selector, item_sku_selector, qty_selector
    )
    if table_rows:
        dom_chosen = [
            (item_sku, qty or 1, qty is None)
            for item_sku, qty in table_rows
            if is_usable_sku(item_sku)
        ]
        if dom_chosen:
            chosen = dom_chosen
    if not chosen and is_usable_sku(sku):
        chosen = [(sku, 1, True)]
    lines: list[tuple[str, str, str, int]] = []
    for item_sku, qty, assumed in chosen:
        if assumed:
            logger.info(
                "Store order %s SKU %s quantity assumed as 1",
                order_id,
                item_sku,
            )
        lines.append((order_id, buyer, item_sku, qty))
    if lines:
        logger.info(
            "Store order %s: %s SKU(s) from the drawer",
            order_id,
            len(lines),
        )
    try:
        await _close_items(page, items_selector, drawer_selector)
    except Exception as exc:
        logger.info("Drawer close for %s: %s", order_id, exc)
    return lines


async def scrape_store_orders(
    page: Page,
    locators: dict[str, str],
    *,
    need_qty: bool,
    on_status: Optional[Callable[[str], None]] = None,
) -> list[tuple[str, str, str, int]]:
    """Read non-eBay orders from the awaiting-shipment grid.

    A combined shipment is one grid row labeled '(Multiple)' with a SKU
    cell of '(2 Items)'. That text is not a SKU. Child orders are their
    own rows once the group is expanded, and eBay orders among them are
    left to the eBay scrape. Orders that begin with INV2 or INV- are custom
    and ignored. Any other order whose SKU cell is an item count is opened
    so the drawer can supply the SKUs.
    """
    rows = await _collect_grid(page, locators["shipstation_footer"])
    lines: list[tuple[str, str, str, int]] = []
    items_selector = locators["shipstation_items"]
    item_sku_selector = (
        locators.get("shipstation_item_sku") or _ITEM_SKU_DEFAULT
    )
    qty_selector = locators.get("shipstation_quantity") or _QUANTITY_DEFAULT
    drawer_selector = (
        locators.get("shipstation_drawer") or "[class*='drawer-container']"
    )
    pending = list(rows)
    seen = {row["id"] for row in pending if row["id"]}
    index = 0
    while index < len(pending):
        row = pending[index]
        index += 1
        order_id = row["order"]
        buyer = row["buyer"] or "?"
        sku = row["sku"]

        kind = classify_store_row(order_id, sku)
        if kind == "combined":
            _note(on_status, "Reading combined order")
            pending.extend(await _reveal_children(page, row["id"], seen))
            logger.info(
                "Skipping combined ShipStation row %s (%s)",
                order_id or "?",
                sku or "no sku",
            )
            continue

        if kind == "skip":
            if is_management_order(order_id):
                logger.info("Skipping management order %s", order_id)
            continue

        _note(on_status, f"Reading store order {order_id}")
        if kind == "multi":
            drawer = await _lines_from_drawer(
                page,
                row["id"],
                order_id,
                buyer,
                "",
                items_selector,
                drawer_selector,
                item_sku_selector,
                qty_selector,
            )
            if drawer:
                lines.extend(drawer)
                continue
            children = await _reveal_children(page, row["id"], seen)
            harvested = [
                (order_id, buyer, child["sku"], 1)
                for child in children
                if is_usable_sku(child["sku"])
            ]
            if harvested:
                lines.extend(harvested)
                if need_qty:
                    logger.info(
                        "Store order %s item quantities assumed as 1",
                        order_id,
                    )
                continue
            logger.warning(
                "ShipStation order %s showed %s and no SKU could be read",
                order_id,
                sku or "(no sku)",
            )
            continue

        if not need_qty:
            lines.append((order_id, buyer, sku, 1))
            continue

        drawer = await _lines_from_drawer(
            page,
            row["id"],
            order_id,
            buyer,
            sku,
            items_selector,
            drawer_selector,
            item_sku_selector,
            qty_selector,
        )
        if drawer:
            lines.extend(drawer)
            continue
        lines.append((order_id, buyer, sku, 1))
        logger.info("Store order %s quantity assumed as 1", order_id)
    logger.info("ShipStation store orders: %s line(s)", len(lines))
    return lines
