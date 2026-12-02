"""Config flow for Ozon Fresh."""

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback

from .const import CONF_REGION, DEFAULT_REGION, DOMAIN


class OzonFreshConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Ozon Fresh."""

    VERSION = 1

    async def async_step_user(self, user_input=None):
        """Handle the initial step."""
        if user_input is not None:
            await self.async_set_unique_id("ozon_fresh_account")
            self._abort_if_unique_id_configured()
            return self.async_create_entry(
                title="Ozon Fresh",
                data={CONF_REGION: user_input[CONF_REGION]},
            )

        schema = vol.Schema(
            {
                vol.Required(CONF_REGION, default=DEFAULT_REGION): str,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema)
