"""Ozon Fresh integration entry point and Home Assistant services."""

import logging

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register integration-wide services."""

    async def async_preview_shopping_list(call: ServiceCall) -> dict:
        """Read open items from a Home Assistant to-do list."""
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
            {
                "uid": item.get("uid"),
                "summary": item.get("summary", ""),
                "description": item.get("description"),
            }
            for item in raw_items
            if item.get("status", "needs_action") == "needs_action"
            and item.get("summary")
        ]
        return {
            "entity_id": entity_id,
            "count": len(items),
            "items": items,
            "ozon_search_performed": False,
            "cart_changed": False,
            "message": "Список прочитан. Поиск и добавление в Ozon Fresh пока не выполнялись.",
        }

    hass.services.async_register(
        DOMAIN,
        "preview_shopping_list",
        async_preview_shopping_list,
        schema=vol.Schema(
            {vol.Required("entity_id"): cv.entity_id}
        ),
        supports_response=SupportsResponse.ONLY,
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry) -> bool:
    """Set up Ozon Fresh from a config entry."""
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = {"region": entry.data.get("region", "")}
    await hass.config_entries.async_forward_entry_setups(entry, ["sensor"])
    return True


async def async_unload_entry(hass: HomeAssistant, entry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, ["sensor"])
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return unload_ok
