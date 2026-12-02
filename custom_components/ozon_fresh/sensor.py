"""Sensors for Ozon Fresh."""

from homeassistant.components.sensor import SensorEntity

from .const import DOMAIN


async def async_setup_entry(hass, entry, async_add_entities):
    """Set up Ozon Fresh sensors."""
    async_add_entities([OzonFreshStatusSensor(entry.entry_id)])


class OzonFreshStatusSensor(SensorEntity):
    """Report whether the Ozon Fresh API adapter is ready."""

    _attr_has_entity_name = True
    _attr_name = "Статус API"
    _attr_icon = "mdi:cloud-alert"

    def __init__(self, entry_id):
        self._attr_unique_id = f"{entry_id}_api_status"

    @property
    def native_value(self):
        """Return the current implementation status."""
        return "Не подключён"

    @property
    def extra_state_attributes(self):
        """Explain the current limitation."""
        return {
            "api_ready": False,
            "message": "API Ozon Fresh и авторизация ещё не подтверждены",
        }
