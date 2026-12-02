"""Data coordinator for Ozon Fresh Bridge."""

from datetime import timedelta

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import OzonFreshApi
from .const import CONF_API_TOKEN, CONF_BRIDGE_URL, DOMAIN


class OzonFreshCoordinator(DataUpdateCoordinator):
    """Poll the bridge for the Ozon account session status."""

    def __init__(self, hass, entry):
        self.api = OzonFreshApi(
            hass,
            entry.data.get(CONF_BRIDGE_URL, ""),
            entry.data.get(CONF_API_TOKEN, ""),
        )
        super().__init__(
            hass,
            logger=__import__("logging").getLogger(__name__),
            name=DOMAIN,
            update_interval=timedelta(minutes=15),
        )

    async def _async_update_data(self):
        """Read the current account session state."""
        try:
            return await self.api.async_status()
        except HomeAssistantError as err:
            raise UpdateFailed(str(err)) from err
