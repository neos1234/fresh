"""Client for the private Ozon Fresh Bridge add-on API."""

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession


class BridgeUnavailable(HomeAssistantError):
    """The local add-on is unreachable."""


class BridgeTimeout(HomeAssistantError):
    """An operation may still be running in Bridge."""


class BridgePaused(HomeAssistantError):
    """Automatic operations are paused pending Ozon verification."""


class LoginRequired(BridgePaused):
    """Ozon no longer accepts this session."""


def cart_change_confirmed(response: dict, sku: str) -> bool:
    """Accept only a positive read-back for this exact SKU."""
    items = response.get("items") if isinstance(response, dict) else None
    return isinstance(items, list) and any(
        isinstance(item, dict) and str(item.get("sku")) == sku and item.get("ok") is True
        for item in items
    )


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
                    timeout=aiohttp.ClientTimeout(total=15 if path == "/api/recovery-status" else 90),
                )
            else:
                request = self._session.post(
                    f"{self._base_url}{path}",
                    json=payload,
                    headers=self._headers,
                    timeout=aiohttp.ClientTimeout(total=300),
                )
            async with request as response:
                if response.status in (401, 403):
                    raise HomeAssistantError(
                        "Bridge отклонил подключение. Проверьте адрес и API-токен аддона."
                    )
                try:
                    result = await response.json(content_type=None)
                except ValueError as err:
                    raise HomeAssistantError(
                        f"Некорректный ответ Bridge (HTTP {response.status})."
                    ) from err
                if not isinstance(result, dict):
                    raise HomeAssistantError("Bridge вернул неожиданный формат данных.")
                if response.status >= 400:
                    message = str(result.get("error") or result.get("detail") or f"Bridge HTTP {response.status}")
                    lowered = message.casefold()
                    if response.status == 423 or "antibot" in lowered or "abt-challenge" in lowered:
                        raise BridgePaused("Требуется проверка Ozon в Bridge.")
                    if any(key in lowered for key in ("session_expired", "signed out", "auth_expired")):
                        raise LoginRequired("Сессия истекла. Войдите в Ozon через Bridge.")
                    if response.status == 504 or any(key in lowered for key in ("timeout", "timed out", "тайм-аут", "таймаут")):
                        raise BridgeTimeout("Тайм-аут ожидания ответа Ozon.")
                    raise HomeAssistantError(message)
                return result
        except TimeoutError as err:
            raise BridgeTimeout("Тайм-аут ожидания ответа Ozon Fresh Bridge.") from err
        except aiohttp.ClientConnectorError as err:
            raise BridgeUnavailable(
                "Не удалось подключиться к Ozon Fresh Bridge. Проверьте запуск аддона и внутренний адрес."
            ) from err
        except aiohttp.ClientConnectionError as err:
            # The server may have received the request, so avoid an immediate replay.
            raise BridgeTimeout("Соединение с Ozon Fresh Bridge прервано.") from err
        except aiohttp.ClientError as err:
            raise HomeAssistantError("Ошибка запроса к Ozon Fresh Bridge.") from err

    async def async_status(self) -> dict:
        """Read the Ozon account session status."""
        return await self._request("/api/status")

    async def async_recovery_status(self) -> dict:
        """Read the Bridge circuit-breaker state without making an Ozon request."""
        return await self._request("/api/recovery-status")

    async def async_favorites(self) -> dict:
        """Read the account favorites."""
        return await self._request("/api/favorites")

    async def async_preview_items(self, items: list[str], *, first_only: bool = False) -> dict:
        """Give each distinct query its own timeout, preserving the original row order."""
        if len(items) > 100 or any(len(item.strip()) > 160 for item in items):
            raise HomeAssistantError("Допустимо до 100 названий длиной до 160 символов.")
        matches = []
        by_name = {}
        for item in items:
            name = item.strip()
            if not name:
                continue
            key = name.casefold()
            if key not in by_name:
                payload = {"items": [name]}
                if first_only:
                    payload["first_only"] = True
                response = await self._request("/api/match", payload=payload)
                rows = response.get("matches")
                if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
                    raise HomeAssistantError("Bridge вернул некорректный результат подбора.")
                match = rows[0]
                if str(match.get("query", "")).casefold() != key:
                    raise HomeAssistantError("Ответ Bridge не соответствует запросу.")
                by_name[key] = match
            matches.append({**by_name[key], "query": name})
        return {"matches": matches, "count": len(matches)}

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
