"""Client for the private Ozon Fresh Bridge add-on API."""

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession


class OzonFreshApi:
    """Call the add-on's token-protected internal API."""

    def __init__(self, hass: HomeAssistant, base_url: str, api_token: str) -> None:
        self._session = async_get_clientsession(hass)
        self._base_url = base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {api_token}"}

    async def async_preview_items(self, items: list[str]) -> dict:
        """Match shopping-list names against favorites, then rated catalog results."""
        try:
            async with self._session.post(
                f"{self._base_url}/api/match",
                json={"items": items},
                headers=self._headers,
                timeout=aiohttp.ClientTimeout(total=120),
            ) as response:
                payload = await response.json(content_type=None)
                if response.status >= 400:
                    raise HomeAssistantError(
                        payload.get("error", f"Bridge returned HTTP {response.status}")
                    )
                return payload
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HomeAssistantError(
                "Не удалось связаться с Ozon Fresh Bridge. Проверьте аддон, внутренний адрес и API-токен."
            ) from err

    async def async_add_to_cart(self, items: list[dict]) -> None:
        """Cart changes are deliberately disabled in this release."""
        raise HomeAssistantError(
            "Добавление в корзину пока отключено. Предпросмотр не изменил корзину."
        )
