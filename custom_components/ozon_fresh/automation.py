"""Automatic synchronization of todo.shopping_list with the Ozon cart."""

import asyncio
import logging
import math
import re
import time
from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.exceptions import ServiceNotFound
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store

from .api import OzonFreshApi
from .const import CONF_API_TOKEN, CONF_BRIDGE_URL

_LOGGER = logging.getLogger(__name__)
_ENTITY_ID = "todo.shopping_list"
_STORE_VERSION = 1
_TIMEOUT_BACKOFF = timedelta(minutes=10)

_QUANTITY_RE = re.compile(
    r"(?<![\w])(?P<amount>\d+(?:[.,]\d+)?)\s*(?P<unit>кг|килограмм(?:а|ов)?|г|гр|грамм(?:а|ов)?|л|литр(?:а|ов)?|мл|шт|штук(?:а|и)?)(?![\w])",
    re.IGNORECASE,
)
_PACK_RE = re.compile(r"(?<![\w])(\d+(?:[.,]\d+)?)\s*(кг|г|гр|л|мл)(?![\w])", re.IGNORECASE)


def _parse_request(summary):
    """Return product name, requested amount and normalized unit."""
    match = _QUANTITY_RE.search(summary)
    if not match:
        return summary.strip(), 1.0, "шт"
    name = (summary[:match.start()] + " " + summary[match.end():]).strip(" ,;:-")
    amount = float(match.group("amount").replace(",", "."))
    unit = match.group("unit").casefold()
    if unit.startswith(("кг", "килограмм")):
        unit = "kg"
    elif unit in ("г", "гр") or unit.startswith("грамм"):
        unit = "g"
    elif unit == "л" or unit.startswith("литр"):
        unit = "l"
    elif unit == "мл":
        unit = "ml"
    else:
        unit = "шт"
    return name, amount, unit


def _pack_size(card, requested_unit):
    """Find package weight/volume in product-card data; return grams or ml."""
    import json
    for amount, unit in _PACK_RE.findall(json.dumps(card, ensure_ascii=False, default=str)):
        value = float(amount.replace(",", "."))
        unit = unit.casefold()
        if unit == "кг":
            value, dimension = value * 1000, "g"
        elif unit in ("г", "гр"):
            dimension = "g"
        elif unit == "л":
            value, dimension = value * 1000, "ml"
        else:
            dimension = "ml"
        if dimension == requested_unit and value > 0:
            return value
    return None


def _cart_quantity(items, sku):
    """Read the current quantity for an exact SKU."""
    for item in items:
        if not isinstance(item, dict):
            continue
        if str(item.get("sku", item.get("id", ""))) != sku:
            continue
        for key in ("quantity", "count", "qty"):
            value = item.get(key)
            if isinstance(value, (int, float)):
                return int(value)
    return 0



async def async_start_shopping_list_sync(hass: HomeAssistant, entry):
    """Sync the shopping list in the background, add matched SKUs once, and clear received items."""
    api = OzonFreshApi(
        hass,
        entry.data.get(CONF_BRIDGE_URL, ""),
        entry.data.get(CONF_API_TOKEN, ""),
    )
    store = Store(hass, _STORE_VERSION, f"ozon_fresh.shopping_list.{entry.entry_id}")
    saved = await store.async_load() or {}
    tracked = saved.get("tracked", {})
    bridge_was_blocked = False
    timeout_retry_after = 0.0
    sync_in_progress = False
    sync_requested = False
    retry_task = None
    startup_ready = False
    list_revision = 0
    if not isinstance(tracked, dict):
        tracked = {}

    async def retry_after_timeout():
        nonlocal retry_task
        await asyncio.sleep(_TIMEOUT_BACKOFF.total_seconds())
        retry_task = None
        _LOGGER.info("Retrying Ozon Fresh shopping-list sync after timeout backoff")
        await sync()

    async def check_bridge_recovery(_now=None):
        """Watch the local Bridge lock and resume once its own probe clears it."""
        nonlocal bridge_was_blocked, timeout_retry_after, retry_task
        try:
            status = await api.async_recovery_status()
        except Exception as err:
            _LOGGER.debug("Could not read Ozon Bridge recovery state: %s", err)
            return

        is_blocked = bool(status.get("antibot_blocked", False))
        if bridge_was_blocked and not is_blocked:
            bridge_was_blocked = False
            timeout_retry_after = 0.0
            if retry_task is not None and not retry_task.done():
                retry_task.cancel()
            retry_task = None
            _LOGGER.warning(
                "Ozon Bridge reports that the session recovered; automatically resuming shopping-list synchronization"
            )
            hass.async_create_task(sync())
        else:
            bridge_was_blocked = is_blocked

    async def sync(_now=None):
        nonlocal tracked, bridge_was_blocked, timeout_retry_after, sync_in_progress, sync_requested, retry_task
        if not startup_ready:
            _LOGGER.debug("Shopping-list sync deferred until Home Assistant startup is complete")
            return
        # Collapse changes arriving during a running lookup into one immediate follow-up pass.
        if sync_in_progress:
            sync_requested = True
            _LOGGER.debug("Shopping-list change queued: previous sync is still active")
            return
        now = time.monotonic()
        if now < timeout_retry_after:
            remaining = max(1, int(timeout_retry_after - now))
            _LOGGER.info(
                "Shopping-list change retained; timeout backoff is active for %s more seconds",
                remaining,
            )
            if retry_task is None or retry_task.done():
                retry_task = hass.async_create_task(retry_after_timeout())
            return
        sync_in_progress = True
        _LOGGER.info("Starting Ozon Fresh shopping-list synchronization")
        try:
            response = await hass.services.async_call(
                "todo",
                "get_items",
                {"entity_id": _ENTITY_ID, "status": "needs_action"},
                blocking=True,
                return_response=True,
            )
            if not isinstance(response, dict):
                raise ValueError("Home Assistant не вернул список покупок")
            raw = response.get(_ENTITY_ID, {}).get("items", [])
            active = {
                str(item.get("uid")): item
                for item in raw
                if item.get("uid") and item.get("summary")
                and item.get("status", "needs_action") == "needs_action"
            }
            completed_response = await hass.services.async_call(
                "todo",
                "get_items",
                {"entity_id": _ENTITY_ID, "status": "completed"},
                blocking=True,
                return_response=True,
            )
            completed_raw = (
                completed_response.get(_ENTITY_ID, {}).get("items", [])
                if isinstance(completed_response, dict) else []
            )
            completed = {
                str(item.get("uid")): item
                for item in completed_raw
                if item.get("uid") and item.get("summary")
            }

            # Checking an item off removes its exact tracked SKU from Fresh.
            # If another still-active list row refers to the same SKU, keep it.
            checked_off = [
                (uid, value) for uid, value in tracked.items()
                if uid in completed and value.get("sku")
            ]
            for uid, value in checked_off:
                sku = str(value["sku"])
                used_by_active_row = any(
                    other_uid != uid
                    and str(other_value.get("sku", "")) == sku
                    and other_uid in active
                    for other_uid, other_value in tracked.items()
                )
                if not used_by_active_row:
                    await api.async_remove_from_cart([sku])
                    _LOGGER.info(
                        "Checked-off shopping-list item removed from Ozon Fresh cart: %s (SKU %s)",
                        value.get("summary", completed[uid].get("summary", "")), sku,
                    )
                tracked.pop(uid, None)

            # Remove only items whose exact SKU has a confirmed received=True result.
            received_by_sku = {}
            sku_values = sorted({
                str(value.get("sku"))
                for uid, value in tracked.items()
                if uid in active and value.get("sku")
            })
            if sku_values:
                bought = await api.async_bought_items(sku_values)
                for purchase in bought.get("items", []):
                    if purchase.get("sku") and purchase.get("received") is True:
                        received_by_sku[str(purchase["sku"])] = True

            changed = False
            for uid, value in list(tracked.items()):
                if uid not in active:
                    tracked.pop(uid, None)
                    active.pop(uid, None)
                    changed = True
                    continue
                sku = str(value.get("sku", ""))
                if sku and received_by_sku.get(sku):
                    await hass.services.async_call(
                        "todo", "remove_item",
                        {"entity_id": _ENTITY_ID, "item": uid},
                        blocking=True,
                    )
                    tracked.pop(uid, None)
                    active.pop(uid, None)
                    changed = True

            # Parse amount and unit before product matching.
            pending = [
                (uid, str(item.get("summary", "")).strip())
                for uid, item in active.items()
                if uid not in tracked and str(item.get("summary", "")).strip()
            ]
            _LOGGER.info(
                "Shopping-list snapshot: active=%d, tracked=%d, new=%d",
                len(active), len(tracked), len(pending),
            )
            if pending:
                _LOGGER.info("Matching %d new shopping-list item(s): %s", len(pending), [summary for _, summary in pending])
                parsed = {uid: _parse_request(summary) for uid, summary in pending}
                matching_revision = list_revision
                matches = await api.async_preview_items([data[0] for data in parsed.values()])

                # Discard results if the list changed while Ozon was searching.
                if list_revision != matching_revision:
                    _LOGGER.info(
                        "Shopping list changed during Ozon matching; discarding stale search results"
                    )
                    sync_requested = True
                    pending = []

                # Refresh the list after the potentially long Ozon search.
                if pending:
                    latest_response = await hass.services.async_call(
                        "todo", "get_items",
                        {"entity_id": _ENTITY_ID, "status": "needs_action"},
                        blocking=True, return_response=True,
                    )
                    latest_raw = (
                        latest_response.get(_ENTITY_ID, {}).get("items", [])
                        if isinstance(latest_response, dict) else []
                    )
                    latest_active = {
                        str(item.get("uid")): str(item.get("summary", "")).strip()
                        for item in latest_raw
                        if item.get("uid") and item.get("summary")
                        and item.get("status", "needs_action") == "needs_action"
                    }
                    stale_pending = [
                        summary for uid, summary in pending
                        if latest_active.get(uid) != summary
                    ]
                    if stale_pending:
                        _LOGGER.info(
                            "Skipping shopping-list rows removed or renamed during matching: %s",
                            stale_pending,
                        )
                        pending = [
                            (uid, summary) for uid, summary in pending
                            if latest_active.get(uid) == summary
                        ]
                by_query = {
                    str(match.get("query", "")).casefold(): match
                    for match in matches.get("matches", [])
                }
                for uid, summary in pending:
                    # Confirm the exact todo row still exists before processing its match.
                    current_response = await hass.services.async_call(
                        "todo", "get_items",
                        {"entity_id": _ENTITY_ID, "status": "needs_action"},
                        blocking=True, return_response=True,
                    )
                    current_raw = (
                        current_response.get(_ENTITY_ID, {}).get("items", [])
                        if isinstance(current_response, dict) else []
                    )
                    row_is_current = any(
                        str(item.get("uid", "")) == uid
                        and str(item.get("summary", "")).strip() == summary
                        and item.get("status", "needs_action") == "needs_action"
                        for item in current_raw
                    )
                    if not row_is_current:
                        _LOGGER.info(
                            "Skipping stale Ozon match because shopping-list row was removed or renamed: %s",
                            summary,
                        )
                        continue

                    product_name, amount, unit = parsed[uid]
                    match = by_query.get(product_name.casefold(), {})
                    candidates = match.get("candidates", [])
                    candidate = next(
                        (item for item in candidates if isinstance(item, dict) and str(item.get("sku", "")).isdigit()),
                        None,
                    )
                    if not candidate:
                        _LOGGER.warning(
                            "No Fresh product candidate found for shopping-list item %r (parsed query %r); item remains in the list",
                            summary, product_name,
                        )
                        continue
                    sku = str(candidate["sku"])
                    target_quantity = int(amount) if unit == "шт" else None
                    if unit != "шт":
                        card = await api.async_product_details(sku)
                        pack_size = _pack_size(card, unit)
                        if pack_size is None:
                            _LOGGER.warning(
                                "Cannot calculate package count for %s: no matching pack size in card; leaving item pending",
                                summary,
                            )
                            continue
                        requested_base = amount * (1000 if unit in ("kg", "l") else 1)
                        target_quantity = max(1, math.ceil(requested_base / pack_size))
                    cart_data = await api.async_cart()
                    cart_items = cart_data.get("items", []) if isinstance(cart_data, dict) else []
                    current_quantity = _cart_quantity(cart_items, sku)
                    if current_quantity < target_quantity:
                        # Recheck after Ozon reads, immediately before mutating the cart.
                        final_response = await hass.services.async_call(
                            "todo", "get_items",
                            {"entity_id": _ENTITY_ID, "status": "needs_action"},
                            blocking=True, return_response=True,
                        )
                        final_raw = (
                            final_response.get(_ENTITY_ID, {}).get("items", [])
                            if isinstance(final_response, dict) else []
                        )
                        still_current = any(
                            str(item.get("uid", "")) == uid
                            and str(item.get("summary", "")).strip() == summary
                            and item.get("status", "needs_action") == "needs_action"
                            for item in final_raw
                        )
                        if not still_current:
                            _LOGGER.info(
                                "Not adding stale Ozon match; shopping-list row is no longer active: %s",
                                summary,
                            )
                            continue
                        add_response = await api.async_add_to_cart(
                            [{"sku": sku, "quantity": target_quantity}]
                        )
                        add_results = add_response.get("items", []) if isinstance(add_response, dict) else []
                        add_result = next(
                            (
                                item for item in add_results
                                if isinstance(item, dict) and str(item.get("sku", "")) == sku
                            ),
                            None,
                        )
                        if not isinstance(add_result, dict) or add_result.get("ok") is not True:
                            detail = (
                                add_result.get("detail", "Bridge не подтвердил наличие товара в корзине")
                                if isinstance(add_result, dict)
                                else "Bridge не вернул результат проверки корзины"
                            )
                            _LOGGER.warning(
                                "Ozon Fresh did not confirm cart addition for %s (SKU %s): %s; item remains pending",
                                summary, sku, detail,
                            )
                            continue
                    tracked[uid] = {
                        "summary": summary,
                        "sku": sku,
                        "requested_quantity": target_quantity,
                        "unit": unit,
                    }
                    changed = True
                    _LOGGER.info(
                        "Shopping-list item synced: %s (SKU %s; target=%s; current=%s)",
                        summary, sku, target_quantity, current_quantity,
                    )

            if changed:
                await store.async_save({"tracked": tracked})
        except Exception as err:
            error_text = str(err).casefold()
            if isinstance(err, ServiceNotFound) and "todo.get_items" in error_text:
                _LOGGER.error(
                    "todo.get_items is unavailable after Home Assistant startup; automatic sync is not started. "
                    "Check that the Home Assistant Shopping list integration is loaded."
                )
            elif "antibot" in error_text or "abt-challenge" in error_text:
                bridge_was_blocked = True
                _LOGGER.warning(
                    "Ozon antibot lock is active in Bridge; waiting for its automatic recovery check"
                )
            elif (
                isinstance(err, TimeoutError)
                or "timeout" in error_text
                or "timed out" in error_text
                or "тайм-аут" in error_text
                or "таймаут" in error_text
            ):
                timeout_retry_after = time.monotonic() + _TIMEOUT_BACKOFF.total_seconds()
                _LOGGER.warning(
                    "Ozon Bridge request timed out; shopping-list items remain unchanged; automatic retry in %s minutes",
                    int(_TIMEOUT_BACKOFF.total_seconds() // 60),
                )
                if retry_task is None or retry_task.done():
                    retry_task = hass.async_create_task(retry_after_timeout())
            else:
                _LOGGER.exception("Automatic Ozon shopping-list synchronization failed")
        finally:
            sync_in_progress = False
            if sync_requested:
                sync_requested = False
                hass.async_create_task(sync())

    def handle_list_state_change(event):
        nonlocal list_revision
        if not startup_ready:
            return
        list_revision += 1
        _LOGGER.info(
            "Home Assistant shopping-list entity changed (%s); scheduling Ozon Fresh sync",
            _ENTITY_ID,
        )
        hass.add_job(sync)

    def start_sync_after_homeassistant_start(event=None):
        nonlocal startup_ready
        startup_ready = True
        if not hass.services.has_service("todo", "get_items"):
            _LOGGER.error(
                "todo.get_items is not registered after Home Assistant startup; "
                "automatic sync is not started. Check the Home Assistant Shopping list integration."
            )
            return
        # Do not block Home Assistant setup on a potentially slow Ozon search.
        hass.async_create_task(sync())

    unsubscribe_state = async_track_state_change_event(
        hass, [_ENTITY_ID], handle_list_state_change
    )
    unsubscribe_recovery = async_track_time_interval(
        hass, check_bridge_recovery, timedelta(minutes=1)
    )
    if hass.is_running:
        start_sync_after_homeassistant_start()
    else:
        hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STARTED, start_sync_after_homeassistant_start
        )

    def unsubscribe():
        unsubscribe_state()
        unsubscribe_recovery()
        if retry_task is not None:
            retry_task.cancel()

    return unsubscribe
