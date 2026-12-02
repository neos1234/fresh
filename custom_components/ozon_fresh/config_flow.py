"""Config flow for Ozon Fresh."""

import voluptuous as vol

from homeassistant import config_entries

from .const import (
    CONF_API_TOKEN,
    CONF_BRIDGE_URL,
    CONF_REGION,
    DEFAULT_BRIDGE_URL,
    DEFAULT_REGION,
    DOMAIN,
)


def _schema(defaults=None):
    defaults = defaults or {}
    return vol.Schema(
        {
            vol.Required(
                CONF_BRIDGE_URL,
                default=defaults.get(CONF_BRIDGE_URL, DEFAULT_BRIDGE_URL),
            ): str,
            vol.Required(CONF_API_TOKEN, default=defaults.get(CONF_API_TOKEN, "")): vol.All(str, vol.Length(min=40)),
            vol.Optional(
                CONF_REGION,
                default=defaults.get(CONF_REGION, DEFAULT_REGION),
            ): str,
        }
    )


class OzonFreshConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle initial setup and reconfiguration."""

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
        return self.async_show_form(step_id="user", data_schema=_schema())

    async def async_step_reconfigure(self, user_input=None):
        """Allow existing installations to add or rotate the bridge token."""
        entry = self._get_reconfigure_entry()
        if user_input is not None:
            self.hass.config_entries.async_update_entry(
                entry,
                data={
                    CONF_REGION: user_input.get(CONF_REGION, DEFAULT_REGION),
                    CONF_BRIDGE_URL: user_input[CONF_BRIDGE_URL].rstrip("/"),
                    CONF_API_TOKEN: user_input[CONF_API_TOKEN].strip(),
                },
            )
            await self.hass.config_entries.async_reload(entry.entry_id)
            return self.async_abort(reason="reconfigure_successful")
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_schema(entry.data),
        )
