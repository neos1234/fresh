"""Config flow for Ozon Fresh."""

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback

from .const import (
    CONF_API_TOKEN,
    CONF_BRIDGE_URL,
    CONF_REGION,
    DEFAULT_BRIDGE_URL,
    DEFAULT_REGION,
    DOMAIN,
)


class OzonFreshConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle the initial setup."""

    VERSION = 2

    async def async_step_user(self, user_input=None):
        """Collect the local bridge connection details."""
        if user_input is not None:
            await self.async_set_unique_id("ozon_fresh_account")
            self._abort_if_unique_id_configured()
            return self.async_create_entry(
                title="Ozon Fresh",
                data={
                    CONF_REGION: user_input.get(CONF_REGION, DEFAULT_REGION),
                    CONF_BRIDGE_URL: user_input[CONF_BRIDGE_URL].rstrip("/"),
                    CONF_API_TOKEN: user_input[CONF_API_TOKEN].strip(),
                },
            )

        schema = vol.Schema(
            {
                vol.Required(CONF_BRIDGE_URL, default=DEFAULT_BRIDGE_URL): str,
                vol.Required(CONF_API_TOKEN): str,
                vol.Optional(CONF_REGION, default=DEFAULT_REGION): str,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema)
