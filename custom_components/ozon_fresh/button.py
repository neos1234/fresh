"""Buttons for Ozon Fresh."""

from homeassistant.components.button import ButtonEntity
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN


async def async_setup_entry(hass, entry, async_add_entities):
    """Set up Ozon Fresh buttons."""
    async_add_entities([OzonFreshPreviewButton(entry.entry_id)])


class OzonFreshPreviewButton(ButtonEntity):
    """Placeholder for the future Shopping List preview action."""

    _attr_has_entity_name = True
    _attr_name = "Предпросмотр списка покупок"
    _attr_icon = "mdi:cart-search"

    def __init__(self, entry_id):
        self._attr_unique_id = f"{entry_id}_preview"

    async def async_press(self):
        """Fail safely until matching and preview logic is implemented."""
        raise HomeAssistantError(
            "Предпросмотр пока не реализован: сначала требуется подключить "
            "и проверить API Ozon Fresh. Корзина не изменялась."
        )
