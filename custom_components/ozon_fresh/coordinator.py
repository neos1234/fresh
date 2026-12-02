"""Data coordinator for Ozon Fresh."""

from datetime import timedelta

from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import DOMAIN


class OzonFreshCoordinator(DataUpdateCoordinator):
    """Coordinator placeholder; no remote polling until API is verified."""

    def __init__(self, hass):
        super().__init__(
            hass,
            logger=__import__("logging").getLogger(__name__),
            name=DOMAIN,
            update_interval=timedelta(hours=6),
        )

    async def _async_update_data(self):
        """Expose integration status without making network requests."""
        return {"api_ready": False, "status": "API Ozon Fresh не подключён"}
