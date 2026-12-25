"""Automatic synchronization of todo.shopping_list with the Ozon cart."""

import logging
import math
import re
import time
from datetime import timedelta

from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceNotFound
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store

try:
    from homeassistant.helpers.event import async_track_state_report_event
except ImportError:  # Older Home Assistant versions only expose state changes.
    async_track_state_report_event = None

from .api import (
    BridgePaused,
    BridgeTimeout,
    BridgeUnavailable,
    OzonFreshApi,
    cart_change_confirmed,
)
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
    return " ".join(name.split()), amount, unit


def _pack_size(card, requested_unit):
    """Find package weight/volume in product-card data; return grams or ml."""
    dimension = {"kg": "g", "l": "ml"}.get(requested_unit, requested_unit)
    # Other variants and reviews can mention unrelated package sizes.
    fields = [card.get("title", "")]
    for feature in card.get("characteristics") or []:
        if not isinstance(feature, dict):
            continue
        label = str(feature.get("name", "")).casefold().replace("ё", "е")
        if not any(word in label for word in ("вес", "масса", "объем")):
            continue
        value = str(feature.get("value", "")).strip()
        if re.fullmatch(r"\d+(?:[.,]\d+)?", value):
            units = re.search(r"\b(кг|г|гр|л|мл)\b", label)
            if units:
                value += " " + units.group()
        fields.append(value)
    for field in fields:
        for amount, unit in _PACK_RE.findall(str(field)):
            value = float(amount.replace(",", "."))
            unit = unit.casefold()
            base = "g" if unit in ("кг", "г", "гр") else "ml"
            if base == dimension and value > 0:
                return value * 1000 if unit in ("кг", "л") else value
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


class _ListUnavailable(Exception):
    """The todo integration has not supplied a complete snapshot yet."""


async def async_start_shopping_list_sync(hass: HomeAssistant, entry):
    """Start one event-driven sync worker, scoped to this config entry."""
    api = OzonFreshApi(
        hass, entry.data.get(CONF_BRIDGE_URL, ""), entry.data.get(CONF_API_TOKEN, "")
    )
    store = Store(hass, _STORE_VERSION, f"ozon_fresh.shopping_list.{entry.entry_id}")
    saved = await store.async_load() or {}
    tracked = saved.get("tracked", {})
    if not isinstance(tracked, dict):
        tracked = {}

    async def read_list(status="needs_action"):
        entity = hass.states.get(_ENTITY_ID)
        if entity is None or entity.state in ("unknown", "unavailable"):
            raise _ListUnavailable
        response = await hass.services.async_call(
            "todo", "get_items", {"entity_id": _ENTITY_ID, "status": status},
            blocking=True, return_response=True,
        )
        data = response.get(_ENTITY_ID) if isinstance(response, dict) else None
        rows = data.get("items") if isinstance(data, dict) else None
        if not isinstance(rows, list) or any(
            not isinstance(row, dict) or not row.get("uid") or not row.get("summary")
            for row in rows
        ):
            raise _ListUnavailable
        return {
            str(row["uid"]): str(row["summary"]).strip()
            for row in rows if row.get("status", status) == status
        }

    async def save():
        await store.async_save({"tracked": dict(tracked)})

    async def reconcile_completed(active, completed):
        """Keep the mapping until removal is confirmed, even across a restart."""
        removed = set()
        for uid, value in list(tracked.items()):
            if uid in active and value.get("summary") == active[uid]:
                continue
            sku = str(value["sku"])
            if uid not in active and completed.get(uid) == value.get("summary") and sku not in removed:
                # A row may be unchecked while a preceding cart request runs.
                latest = await read_list()
                if uid in latest or (await read_list("completed")).get(uid) != value["summary"]:
                    continue
                shared = any(
                    other in latest and str(row["sku"]) == sku
                    for other, row in tracked.items() if other != uid
                )
                if not shared:
                    result = await api.async_remove_from_cart([sku])
                    if not cart_change_confirmed(result, sku):
                        _LOGGER.warning("Ozon did not confirm removal of SKU %s, keeping the mapping", sku)
                        continue
                    removed.add(sku)
            tracked.pop(uid)
            await save()

    async def match_pending(active):
        """Match one name at a time and commit each confirmed change immediately."""
        matches = {}
        for uid, summary in active.items():
            previous = tracked.get(uid)
            if previous and previous.get("summary") == summary:
                continue
            name, amount, unit = _parse_request(summary)
            if (
                not name or len(name) > 160 or not math.isfinite(amount) or amount <= 0
                or (unit == "шт" and (not amount.is_integer() or amount > 99))
            ):
                _LOGGER.warning("Skipping a shopping-list row with invalid quantity or name")
                continue
            if (await read_list()).get(uid) != summary:
                continue
            key = name.casefold()
            if key not in matches:
                response = await api.async_preview_items([name], first_only=True)
                matches[key] = response["matches"][0]
            candidates = matches[key].get("candidates") or []
            candidate = next((
                item for item in candidates
                if isinstance(item, dict) and str(item.get("sku", "")).isdigit()
            ), None)
            if not candidate:
                _LOGGER.warning("No Fresh match for %r, leaving the row pending", summary)
                continue
            sku = str(candidate["sku"])
            if (await read_list()).get(uid) != summary:
                continue
            if unit == "шт":
                target = int(amount)
            else:
                card = matches[key].get("selected_pack")
                if not isinstance(card, dict) or str(card.get("sku")) != sku:
                    card = await api.async_product_details(sku)
                pack_size = _pack_size(card, unit)
                if not pack_size:
                    _LOGGER.warning("No compatible package size for SKU %s", sku)
                    continue
                requested = amount * (1000 if unit in ("kg", "l") else 1)
                if not math.isfinite(requested) or requested > 99 * pack_size:
                    _LOGGER.warning("Requested quantity for SKU %s exceeds the cart limit", sku)
                    continue
                target = max(1, math.ceil(requested / pack_size))

            cart = await api.async_cart()
            items = cart.get("items")
            if not isinstance(items, list):
                raise HomeAssistantError("Bridge не вернул содержимое корзины.")
            current = _cart_quantity(items, sku)
            if (await read_list()).get(uid) != summary:
                continue
            if current < target:
                if isinstance(cart.get("total_items"), int) and len(items) < cart["total_items"]:
                    _LOGGER.warning("Incomplete Ozon cart snapshot, skipping SKU %s", sku)
                    continue
                result = await api.async_add_to_cart([{"sku": sku, "quantity": target}])
                if not cart_change_confirmed(result, sku):
                    _LOGGER.warning("Ozon did not confirm addition of SKU %s, leaving the row pending", sku)
                    continue
            tracked[uid] = {
                "summary": summary, "sku": sku, "requested_quantity": target, "unit": unit,
                "needs_order_baseline": True,
            }
            await save()
            _LOGGER.info("Shopping-list item synced (SKU %s, target %s)", sku, target)

    async def reconcile_received(active):
        """A previous delivery of this SKU must not delete a newly added row."""
        skus = sorted({
            str(value["sku"]) for uid, value in tracked.items()
            if uid in active and value.get("summary") == active[uid]
        })
        received = {}
        for offset in range(0, len(skus), 100):
            bought = await api.async_bought_items(skus[offset:offset + 100])
            if not isinstance(bought.get("items"), list):
                raise HomeAssistantError("Bridge не вернул данные о покупках.")
            for item in bought["items"]:
                if item.get("received") is True and item.get("sku"):
                    received[str(item["sku"])] = item.get("order_number")
        for uid, value in list(tracked.items()):
            if uid not in active or value["summary"] != active[uid]:
                continue
            sku = str(value["sku"])
            if value.pop("needs_order_baseline", False):
                if sku in received:
                    value["previous_order"] = received[sku]
                await save()
                continue
            if sku not in received or (
                "previous_order" in value and value["previous_order"] == received[sku]
            ):
                continue
            if (await read_list()).get(uid) != value["summary"]:
                continue
            await hass.services.async_call(
                "todo", "remove_item", {"entity_id": _ENTITY_ID, "item": uid}, blocking=True
            )
            tracked.pop(uid)
            await save()

    ready = False
    stopped = False
    worker = None
    queued = False
    waiting = None
    retry_at = 0.0
    require_auth = False
    unsubscribe_start = None
    last_snapshot = None
    report_only = False

    def defer(reason, delay=60):
        nonlocal waiting, retry_at
        if reason != waiting:
            _LOGGER.warning("Ozon Fresh sync paused. %s", reason)
        waiting = reason
        retry_at = time.monotonic() + delay

    async def sync(check_snapshot):
        nonlocal worker, queued, waiting, require_auth, last_snapshot
        try:
            if not hass.services.has_service("todo", "get_items"):
                raise _ListUnavailable
            # This endpoint reads local state only. Never infer a successful
            # login from the mere disappearance of the antibot flag.
            status = await api.async_recovery_status()
            state = status.get("state")
            if status.get("antibot_blocked") or state in ("antibot", "manual_review", "login_pending"):
                raise BridgePaused("Ожидается подтверждение в Ozon Fresh Bridge.")
            if state == "auth_expired":
                raise BridgePaused("Сессия истекла. Войдите в Ozon через Bridge.")
            if require_auth and state != "authenticated":
                defer("Ожидается подтверждённый вход в Ozon Fresh Bridge.")
                return
            require_auth = False
            active = await read_list()
            completed = await read_list("completed")
            if check_snapshot and not waiting and (active, completed) == last_snapshot:
                return
            await reconcile_completed(active, completed)
            await match_pending(active)
            await reconcile_received(active)
            last_snapshot = active, completed
            if waiting:
                _LOGGER.info("Ozon Fresh shopping-list sync resumed")
            waiting = None
        except (ServiceNotFound, _ListUnavailable):
            defer("Список покупок пока недоступен. Повтор через минуту.")
        except BridgePaused as err:
            require_auth = True
            defer(str(err))
        except BridgeUnavailable:
            defer("Нет связи с Bridge. Повтор через минуту.")
        except (BridgeTimeout, TimeoutError):
            defer("Тайм-аут Bridge. Повтор через 10 минут.", _TIMEOUT_BACKOFF.total_seconds())
        except HomeAssistantError as err:
            waiting = None
            _LOGGER.error("Ozon Fresh sync failed. %s", err)
        except Exception:
            waiting = None
            _LOGGER.exception("Automatic Ozon shopping-list synchronization failed")
        finally:
            worker = None
            if queued:
                queued = False
                schedule(only_if_changed=report_only)

    @callback
    def schedule(event=None, *, only_if_changed=False):
        nonlocal worker, queued, report_only
        if stopped or not ready or time.monotonic() < retry_at:
            return
        if worker is not None:
            report_only = only_if_changed and (not queued or report_only)
            queued = True
            return
        worker = entry.async_create_background_task(
            hass, sync(only_if_changed), "Ozon Fresh shopping-list sync", eager_start=False
        )

    @callback
    def reported(event):
        # Renaming a row can leave the number of open items unchanged.
        schedule(only_if_changed=True)

    @callback
    def retry(_now):
        if waiting and worker is None:
            schedule()

    @callback
    def start(event=None):
        nonlocal ready, unsubscribe_start
        unsubscribe_start = None
        ready = True
        schedule()

    unsubscribe_state = async_track_state_change_event(hass, [_ENTITY_ID], schedule)
    unsubscribe_report = (
        async_track_state_report_event(hass, [_ENTITY_ID], reported)
        if async_track_state_report_event else None
    )
    unsubscribe_retry = async_track_time_interval(hass, retry, timedelta(seconds=30))
    if hass.is_running:
        start()
    else:
        unsubscribe_start = hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, start)

    @callback
    def unsubscribe():
        nonlocal stopped
        stopped = True
        unsubscribe_state()
        unsubscribe_retry()
        if unsubscribe_report is not None:
            unsubscribe_report()
        if unsubscribe_start is not None:
            unsubscribe_start()
        if worker is not None:
            worker.cancel()

    return unsubscribe
