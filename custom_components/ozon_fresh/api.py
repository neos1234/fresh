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

    async def _request(self, path: str, *, payload: dict | None = None) -> dict:
        try:
            if payload is None:
                request = self._session.get(
                    f"{self._base_url}{path}",
                    headers=self._headers,
                    timeout=aiohttp.ClientTimeout(total=30),
                )
            else:
                request = self._session.post(
                    f"{self._base_url}{path}",
                    json=payload,
                    headers=self._headers,
                    timeout=aiohttp.ClientTimeout(total=300),
                )
            async with request as response:
                result = await response.json(content_type=None)
                if response.status >= 400:
                    raise HomeAssistantError(
                        result.get("error", f"Bridge returned HTTP {response.status}")
                    )
                return result
        except TimeoutError as err:
            raise HomeAssistantError(
                "Тайм-аут ожидания ответа Ozon Fresh Bridge."
            ) from err
        except aiohttp.ClientError as err:
            raise HomeAssistantError(
                "Не удалось связаться с Ozon Fresh Bridge. Проверьте доступность аддона и внутренний адрес."
            ) from err

    async def async_status(self) -> dict:
        """Read the Ozon account session status."""
        return await self._request("/api/status")

    async def async_recovery_status(self) -> dict:
        """Read the Bridge circuit-breaker state without making an Ozon request."""
        return await self._request("/api/recovery-status")

    async def async_favorites(self) -> dict:
        """Read the account favorites."""
        return await self._request("/api/favorites")

    async def async_preview_items(self, items: list[str]) -> dict:
        """Match shopping-list names against favorites and Fresh catalog results."""
        return await self._request("/api/match", payload={"items": items})

    async def async_product_details(self, sku: str) -> dict:
        """Read a product card and its pack/variant characteristics."""
        return await self._request(f"/api/product/{sku}")

    async def async_cart(self) -> dict:
        """Read the current Ozon cart without changing it."""
        return await self._request("/api/cart")

    async def async_bought_items(self, skus: list[str]) -> dict:
        """Check which SKUs were actually received in completed orders."""
        return await self._request("/api/orders/bought-items", payload={"skus": skus})

    async def async_add_to_cart(self, items: list[dict]) -> dict:
        """Add only explicitly selected product SKUs to the cart."""
        return await self._request("/api/cart/add", payload={"items": items})

    async def async_remove_from_cart(self, skus: list[str]) -> dict:
        """Remove exact product SKUs from the cart."""
        return await self._request("/api/cart/remove", payload={"skus": skus})
