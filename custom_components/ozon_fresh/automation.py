"""Automatic synchronization of todo.shopping_list with the Ozon cart."""

import logging
from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store

from .api import OzonFreshApi
from .const import CONF_API_TOKEN, CONF_BRIDGE_URL

_LOGGER = logging.getLogger(__name__)
_ENTITY_ID = "todo.shopping_list"
_STORE_VERSION = 1
_INTERVAL = timedelta(minutes=1)


async def async_start_shopping_list_sync(hass: HomeAssistant, entry):
    """Poll the shopping list, add matched SKUs once, and clear received items."""
    api = OzonFreshApi(
        hass,
        entry.data.get(CONF_BRIDGE_URL, ""),
        entry.data.get(CONF_API_TOKEN, ""),
    )
    store = Store(hass, _STORE_VERSION, f"ozon_fresh.shopping_list.{entry.entry_id}")
    saved = await store.async_load() or {}
    tracked = saved.get("tracked", {})
    if not isinstance(tracked, dict):
        tracked = {}

    async def sync(_now=None):
        nonlocal tracked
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
                    changed = True

            # Search only untracked active rows. Empty/unmatched results are retried next poll.
            pending = [
                (uid, str(item.get("summary", "")).strip())
                for uid, item in active.items()
                if uid not in tracked and str(item.get("summary", "")).strip()
            ]
            if pending:
                matches = await api.async_preview_items([summary for _, summary in pending])
                by_query = {
                    str(match.get("query", "")).casefold(): match
                    for match in matches.get("matches", [])
                }
                for uid, summary in pending:
                    match = by_query.get(summary.casefold(), {})
                    candidates = match.get("candidates", [])
                    candidate = next(
                        (item for item in candidates if isinstance(item, dict) and str(item.get("sku", "")).isdigit()),
                        None,
                    )
                    if not candidate:
                        continue
                    sku = str(candidate["sku"])
                    cart_data = await api.async_cart()
                    cart_items = cart_data.get("items", []) if isinstance(cart_data, dict) else []
                    already = any(
                        isinstance(item, dict)
                        and str(item.get("id", item.get("sku", ""))) == sku
                        for item in cart_items
                    )
                    if not already:
                        await api.async_add_to_cart([{"sku": sku, "quantity": 1}])
                    tracked[uid] = {"summary": summary, "sku": sku}
                    changed = True
                    _LOGGER.info(
                        "Shopping-list item synced to Ozon cart: %s (SKU %s; already_in_cart=%s)",
                        summary, sku, already,
                    )

            if changed:
                await store.async_save({"tracked": tracked})
        except Exception:
            _LOGGER.exception("Automatic Ozon shopping-list synchronization failed")

    await sync()
    return async_track_time_interval(hass, sync, _INTERVAL)
