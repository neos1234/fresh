"""Ozon Fresh API adapter.

No supported Ozon Fresh API endpoints have been verified yet. Keep network
operations disabled until an authorized and stable API contract is established.
"""


class OzonFreshApi:
    """Placeholder API adapter; intentionally performs no network requests."""

    async def async_preview_items(self, items: list[str]) -> list[dict]:
        """Return a clear error until product search is implemented."""
        raise NotImplementedError(
            "Поиск товаров Ozon Fresh пока не подключён: API и авторизация "
            "не подтверждены. Корзина не изменялась."
        )

    async def async_add_to_cart(self, items: list[dict]) -> None:
        """Never claim to add items until a verified API is implemented."""
        raise NotImplementedError(
            "Добавление в корзину пока не реализовано. Корзина не изменялась."
        )
