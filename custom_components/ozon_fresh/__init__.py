"""Ozon Fresh integration entry point and Home Assistant services."""

import logging

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

from .api import OzonFreshApi, cart_change_confirmed
from .automation import _parse_request, async_start_shopping_list_sync
from .const import CONF_API_TOKEN, CONF_BRIDGE_URL, DOMAIN

_LOGGER = logging.getLogger(__name__)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register integration-wide services."""

    async def async_preview_shopping_list(call: ServiceCall) -> dict:
        """Read the Home Assistant list and ask the bridge to find Ozon matches."""
        entity_id = call.data["entity_id"]
        if not entity_id.startswith("todo."):
            raise HomeAssistantError("Укажите entity_id списка todo, например todo.shopping_list")

        response = await hass.services.async_call(
            "todo",
            "get_items",
            {"entity_id": entity_id, "status": "needs_action"},
            blocking=True,
            return_response=True,
        )
        if not isinstance(response, dict):
            raise HomeAssistantError("Home Assistant не вернул данные списка покупок")

        list_data = response.get(entity_id, {})
        raw_items = list_data.get("items", [])
        items = [
            {"uid": item.get("uid"), "summary": item.get("summary", ""), "description": item.get("description")}
            for item in raw_items
            if item.get("status", "needs_action") == "needs_action" and item.get("summary")
        ]

        entries = hass.config_entries.async_entries(DOMAIN)
        if not entries:
            raise HomeAssistantError("Сначала настройте интеграцию Ozon Fresh и подключите Bridge.")
        entry = entries[0]
        if not entry.data.get(CONF_BRIDGE_URL) or not entry.data.get(CONF_API_TOKEN):
            raise HomeAssistantError("Откройте настройки интеграции и выберите «Перенастроить», затем вставьте URL и токен из аддона.")
        api = OzonFreshApi(hass, entry.data.get(CONF_BRIDGE_URL, ""), entry.data.get(CONF_API_TOKEN, ""))
        queries = [_parse_request(item["summary"])[0] for item in items]
        matches = await api.async_preview_items(queries)

        return {
            "entity_id": entity_id,
            "count": len(items),
            "items": items,
            "matches": matches.get("matches", []),
            "ozon_search_performed": any(queries),
            "cart_changed": False,
            "message": "Предпросмотр готов. Действие предпросмотра не изменяет корзину.",
        }

    hass.services.async_register(
        DOMAIN, "preview_shopping_list", async_preview_shopping_list,
        schema=vol.Schema({vol.Required("entity_id"): cv.entity_id}),
        supports_response=SupportsResponse.ONLY,
    )

    async def async_add_selected_to_cart(call: ServiceCall) -> dict:
        """Add one explicitly selected SKU; never place an order."""
        entries = hass.config_entries.async_entries(DOMAIN)
        if not entries:
            raise HomeAssistantError("Сначала настройте интеграцию Ozon Fresh.")
        entry = entries[0]
        api = OzonFreshApi(hass, entry.data.get(CONF_BRIDGE_URL, ""), entry.data.get(CONF_API_TOKEN, ""))
        sku = str(call.data["sku"])
        # Check the live cart first: set_cart_quantity is a setter, but a
        # duplicate guard also avoids touching an item already present.
        cart_data = await api.async_cart()
        cart_items = cart_data.get("items")
        if not isinstance(cart_items, list) or (
            isinstance(cart_data.get("total_items"), int) and len(cart_items) < cart_data["total_items"]
        ):
            raise HomeAssistantError("Не удалось прочитать всю корзину. Добавление отменено.")
        existing = next(
            (
                item for item in cart_items
                if isinstance(item, dict) and str(item.get("id", item.get("sku", ""))) == sku
            ),
            None,
        )
        if existing is not None:
            return {
                "sku": sku,
                "already_in_cart": True,
                "existing_quantity": existing.get("quantity"),
                "added": False,
                "order_placed": False,
                "message": "Товар с этим SKU уже есть в корзине. Повторно не добавлял.",
            }

        selected = [{"sku": sku, "quantity": call.data["quantity"]}]
        result = await api.async_add_to_cart(selected)
        added = cart_change_confirmed(result, sku)
        return {
            "result": result,
            "sku": sku,
            "already_in_cart": False,
            "added": added,
            "order_placed": False,
            "message": "Товар добавлен. Заказ не оформлялся." if added else "Ozon не подтвердил добавление товара.",
        }

    async def async_get_product_details(call: ServiceCall) -> dict:
        """Fetch Ozon product details for a candidate SKU."""
        entries = hass.config_entries.async_entries(DOMAIN)
        if not entries:
            raise HomeAssistantError("Сначала настройте интеграцию Ozon Fresh.")
        entry = entries[0]
        api = OzonFreshApi(hass, entry.data.get(CONF_BRIDGE_URL, ""), entry.data.get(CONF_API_TOKEN, ""))
        return await api.async_product_details(call.data["sku"])

    hass.services.async_register(
        DOMAIN, "get_product_details", async_get_product_details,
        schema=vol.Schema({vol.Required("sku"): vol.All(str, vol.Match("^[0-9]{6,}$"))}),
        supports_response=SupportsResponse.ONLY,
    )

    hass.services.async_register(
        DOMAIN, "add_to_cart", async_add_selected_to_cart,
        schema=vol.Schema({
            vol.Required("sku"): vol.All(str, vol.Match("^[0-9]{6,}$")),
            vol.Required("quantity"): vol.All(vol.Coerce(int), vol.Range(min=1, max=99)),
        }),
        supports_response=SupportsResponse.ONLY,
    )
    return True


async def async_migrate_entry(hass: HomeAssistant, entry) -> bool:
    """Migrate existing installations to the bridge-backed config format."""
    if entry.version == 1:
        hass.config_entries.async_update_entry(entry, version=2)
        return True
    return entry.version == 2


async def async_setup_entry(hass: HomeAssistant, entry) -> bool:
    """Set up Ozon Fresh from a config entry."""
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = {
        "region": entry.data.get("region", ""),
        CONF_BRIDGE_URL: entry.data.get(CONF_BRIDGE_URL, ""),
        CONF_API_TOKEN: entry.data.get(CONF_API_TOKEN, ""),
    }
    hass.data[DOMAIN][entry.entry_id]["shopping_list_unsub"] = await async_start_shopping_list_sync(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, ["sensor"])
    return True


async def async_unload_entry(hass: HomeAssistant, entry) -> bool:
    """Unload the integration platforms."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, ["sensor"])
    if unload_ok:
        entry_data = hass.data[DOMAIN].pop(entry.entry_id, {})
        unsubscribe = entry_data.get("shopping_list_unsub")
        if unsubscribe:
            unsubscribe()
    return unload_ok
