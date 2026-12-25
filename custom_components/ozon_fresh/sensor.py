"""Sensors for Ozon Fresh."""

from homeassistant.components.sensor import SensorEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN


async def async_setup_entry(hass, entry, async_add_entities):
    """Set up Ozon Fresh sensors."""
    from .coordinator import OzonFreshCoordinator

    coordinator = OzonFreshCoordinator(hass, entry)
    await coordinator.async_refresh()
    async_add_entities([OzonFreshStatusSensor(coordinator, entry.entry_id)])


class OzonFreshStatusSensor(CoordinatorEntity, SensorEntity):
    """Report the Ozon buyer session status."""

    _attr_has_entity_name = True
    _attr_name = "Статус аккаунта Ozon"
    _attr_icon = "mdi:account-check"

    def __init__(self, coordinator, entry_id):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry_id}_account_status"

    @property
    def native_value(self):
        """Return the account session state."""
        if not self.coordinator.data:
            return "Нет связи"
        if self.coordinator.data.get("antibot_blocked"):
            return "Требуется проверка Ozon"
        if self.coordinator.data.get("state") == "login_pending":
            return "Ожидается код входа"
        return "Авторизован" if self.coordinator.data.get("signed_in") else "Нужен вход"

    @property
    def extra_state_attributes(self):
        """Expose safe, non-secret session status fields."""
        data = self.coordinator.data or {}
        return {
            "signed_in": data.get("signed_in", False),
            "backup_available": data.get("backup_available", False),
            "detail": data.get("detail"),
            "writes_enabled": data.get("writes_enabled", False),
            "orders_enabled": data.get("orders_enabled", False),
        }
