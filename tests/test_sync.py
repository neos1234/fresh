"""Exercise the actual integration, HTTP routes and matching without contacting Ozon."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import importlib
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

import aiohttp
import httpx
import starlette.applications
import uvicorn


class HAError(Exception):
    pass


class MissingService(HAError):
    pass


class Product(SimpleNamespace):
    def model_dump(self, **kwargs):
        return vars(self)


class LocalHTTP:
    """Adapt HA's aiohttp context manager to the real, in-process ASGI app."""

    def __init__(self, bridge):
        self.transport = httpx.ASGITransport(
            app=bridge.TokenRequired(bridge.internal_app), client=("172.30.32.1", 1234)
        )
        self.errors = []
        self.paths = []

    @asynccontextmanager
    async def request(self, method, url, *, headers, timeout, json=None):
        self.paths.append(urlsplit(url).path)
        if self.errors:
            raise self.errors.pop(0)
        async with httpx.AsyncClient(transport=self.transport) as client:
            response = await client.request(method, url, json=json, headers=headers)
            yield SimpleNamespace(status=response.status_code, json=AsyncMock(return_value=response.json()))

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)


class SyncTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        data = Path(directory.name)
        self.active = {"u1": "Бананы"}
        self.completed = {}
        self.saved = {}
        self.tasks = []
        self.cart = {}
        self.purchases = []
        self.searches = []
        self.products = [
            Product(sku="123456", title="Банан спелый"),
            Product(sku="234567", title="Бананы свежие"),
        ]
        self.cards = {
            "123456": Product(title="Банан спелый 500 г", rating=4.5),
            "234567": Product(title="Бананы свежие 750 г", rating=4.9),
        }
        self.upstream = SimpleNamespace(
            favorites=SimpleNamespace(list_favorites=Mock(return_value=[])),
            session=SimpleNamespace(session_status=Mock(return_value={"signed_in": True})),
            catalog=SimpleNamespace(
                _paginate_tiles=Mock(side_effect=self.search),
                product_details=Mock(side_effect=self.cards.get),
                bought_items=Mock(side_effect=lambda **kw: {"items": self.purchases}),
            ),
            cart=SimpleNamespace(
                get_cart=Mock(side_effect=lambda: {
                    "items": [{"id": sku, "quantity": qty} for sku, qty in self.cart.items()]
                }),
                set_cart_quantity=Mock(side_effect=self.set_quantity),
            ),
        )

        async def run_blocking(operation):
            return operation()

        self.hass = SimpleNamespace(
            is_running=True,
            states=SimpleNamespace(get=lambda _: SimpleNamespace(state="1")),
            bus=Mock(),
            services=SimpleNamespace(
                has_service=Mock(return_value=True), async_call=AsyncMock(side_effect=self.todo),
                async_register=Mock(),
            ),
        )
        self.events = Mock()
        self.clock = SimpleNamespace(monotonic=Mock(return_value=1000))
        self.store = SimpleNamespace(
            async_load=AsyncMock(side_effect=lambda: deepcopy(self.saved)),
            async_save=AsyncMock(side_effect=self.save),
        )
        modules = {
            "homeassistant": Mock(),
            "homeassistant.const": Mock(),
            "homeassistant.core": SimpleNamespace(
                HomeAssistant=object, ServiceCall=object, SupportsResponse=Mock(), callback=lambda f: f
            ),
            "homeassistant.exceptions": SimpleNamespace(HomeAssistantError=HAError, ServiceNotFound=MissingService),
            "homeassistant.helpers": Mock(),
            "homeassistant.helpers.storage": SimpleNamespace(Store=lambda *args: self.store),
            "homeassistant.helpers.event": self.events,
            "homeassistant.helpers.aiohttp_client": SimpleNamespace(async_get_clientsession=lambda hass: hass.http),
            "voluptuous": MagicMock(),
            "ozon_mcp": Mock(),
            "ozon_mcp.services": self.upstream,
            "ozon_mcp.dependencies": SimpleNamespace(get_session=Mock(), run_blocking=run_blocking),
        }
        self.enterContext(patch.dict(sys.modules, modules))
        with patch("pathlib.Path", side_effect=lambda path: data if path == "/data" else Path(path)):
            self.bridge = importlib.import_module("ozon_fresh_bridge.bridge")
        self.assertEqual(self.bridge._DATA, data)
        self.bridge._OZON_MIN_INTERVAL_SECONDS = 0
        self.bridge._FRESH_SEARCH_MIN_INTERVAL_SECONDS = 0
        self.bridge._FRESH_SEARCH_MAX_INTERVAL_SECONDS = 0
        self.hass.http = LocalHTTP(self.bridge)
        self.entry = SimpleNamespace(
            data={"bridge_url": "http://bridge", "api_token": self.bridge._API_TOKEN},
            entry_id="test", async_create_background_task=self.spawn,
        )
        self.hass.config_entries = SimpleNamespace(async_entries=lambda _: [self.entry])
        self.integration = importlib.import_module("custom_components.ozon_fresh")
        self.sync = self.integration.automation
        self.sync.time = self.clock
        self.api = self.integration.OzonFreshApi(self.hass, "http://bridge", self.bridge._API_TOKEN)

    def search(self, path, limit):
        self.assertEqual(limit, 20)
        url = urlsplit(path)
        self.assertEqual(url.path, "/category/supermarket-25000/")
        params = parse_qs(url.query)
        self.assertEqual(params["miniapp"], ["supermarket"])
        self.searches.append(params["text"][0])
        return self.products

    def set_quantity(self, sku, quantity):
        if quantity:
            self.cart[sku] = quantity
        else:
            self.cart.pop(sku, None)
        return {"ok": True}

    def save(self, payload):
        self.saved = deepcopy(payload)

    def todo(self, domain, service, fields, **kwargs):
        self.assertEqual(domain, "todo")
        self.assertEqual(fields["entity_id"], "todo.shopping_list")
        if service == "remove_item":
            del self.active[fields["item"]]
            return
        self.assertEqual(service, "get_items")
        rows = self.active if fields["status"] == "needs_action" else self.completed
        return {"todo.shopping_list": {"items": [
            {"uid": uid, "summary": summary, "status": fields["status"]} for uid, summary in rows.items()
        ]}}

    def spawn(self, hass, coro, name, eager_start):
        self.assertFalse(eager_start)
        task = asyncio.create_task(coro)
        self.tasks.append(task)
        return task

    async def drain(self):
        while self.tasks:
            await self.tasks.pop(0)

    async def start(self):
        self.stop = await self.sync.async_start_shopping_list_sync(self.hass, self.entry)
        self.change = self.events.async_track_state_change_event.call_args.args[2]
        self.report = self.events.async_track_state_report_event.call_args.args[2]
        self.retry = self.events.async_track_time_interval.call_args.args[1]
        await self.drain()

    async def advance(self, seconds=60):
        self.clock.monotonic.return_value += seconds
        self.retry(None)
        await self.drain()

    async def test_real_match_route_no_synonyms_or_late_ingredients(self):
        self.products.extend([
            Product(sku="345678", title="Картофель мытый"),
            Product(sku="456789", title="Пюре детское фруктовое для малышей с бананом"),
        ])
        result = await self.api.async_preview_items(["Бананы", "бананы", "картошка"])
        self.assertEqual(self.searches, ["Бананы", "картошка"])
        self.assertEqual(result["count"], 3)
        first, _, last = result["matches"]
        self.assertEqual([x["sku"] for x in first["candidates"]], ["234567", "123456"])
        self.assertEqual(first["search_variants"], ["Бананы"])
        self.assertEqual(last["candidates"], [])
        self.upstream.favorites.list_favorites.assert_called_once()
        self.upstream.cart.set_cart_quantity.assert_not_called()

    async def test_only_fresh_favorite_is_prioritized(self):
        self.upstream.favorites.list_favorites.return_value = [
            Product(sku="999999", title="Бананы"), self.products[0]
        ]
        await self.start()
        self.assertEqual(self.cart, {"123456": 1})
        self.upstream.catalog.product_details.assert_called_once_with("123456")
        self.upstream.catalog.bought_items.assert_called_once_with(skus=["123456"], scan_orders=1)

    async def test_unavailable_card_is_skipped(self):
        self.cards["234567"].available = False
        await self.start()
        self.assertEqual(self.cart, {"123456": 1})

    async def test_pack_units_and_duplicate_query(self):
        self.active = {"u1": "Бананы 1,6 кг", "u2": "бананы 700 г"}
        await self.start()
        self.assertEqual(self.searches, ["Бананы"])
        self.assertEqual(self.cart, {"234567": 3})
        self.assertEqual(self.upstream.catalog.product_details.call_count, 2)
        self.assertEqual(self.sync._parse_request("молоко 1,5 л"), ("молоко", 1.5, "l"))
        self.assertEqual(self.sync._pack_size({"title": "Молоко 0,9 л"}, "l"), 900)
        self.assertEqual(self.sync._pack_size({"characteristics": [{"name": "Объём, мл", "value": "950"}]}, "l"), 950)
        self.assertIsNone(self.sync._pack_size({"variants": [{"title": "100 г"}]}, "kg"))
        self.assertIsNone(self.sync._pack_size({"title": "100 мл"}, "kg"))

    async def test_dns_refused_then_one_recovery_without_list_change(self):
        self.hass.http.errors = [
            aiohttp.ClientConnectorDNSError(Mock(), OSError("Timeout while contacting DNS servers")),
            aiohttp.ClientConnectorError(Mock(), ConnectionRefusedError()),
        ]
        await self.start()
        self.change(None)
        await self.advance(5)
        self.assertEqual(len(self.hass.http.paths), 1)
        await self.advance(55)
        self.assertFalse(self.cart)
        await self.advance()
        self.assertEqual(self.cart, {"234567": 1})
        calls = list(self.hass.http.paths)
        await self.advance(600)
        self.assertEqual(self.hass.http.paths, calls)

    async def test_expired_session_waits_for_confirmed_login(self):
        self.upstream.catalog._paginate_tiles.side_effect = RuntimeError("[session_expired] signed out")
        await self.start()
        self.assertEqual((await self.api.async_recovery_status())["state"], "auth_expired")
        self.assertFalse((await self.api.async_status())["signed_in"])
        self.upstream.session.session_status.assert_not_called()
        self.upstream.catalog._paginate_tiles.side_effect = self.search
        await self.advance()
        self.assertFalse(self.cart)
        self.bridge._confirm_session()
        await self.advance()
        self.assertEqual(self.cart, {"234567": 1})

    async def test_unblocked_is_not_authenticated(self):
        self.bridge._ANTIBOT_BLOCKED = True
        await self.start()
        self.bridge._ANTIBOT_BLOCKED = False
        for state in ("manual_review", "available", "auth_expired", "login_pending"):
            self.bridge._OZON_STATE.update(state=state)
            await self.advance()
            self.assertFalse(self.searches)
        await self.api.async_status()
        await self.advance()
        self.assertEqual(self.cart, {"234567": 1})

    async def test_timeout_preserves_partial_progress_and_rechecks_cart(self):
        self.active["u2"] = "Молоко"
        self.products.append(Product(sku="345678", title="Молоко"))
        self.cards["345678"] = Product(rating=5)
        original = self.set_quantity

        def disconnect(sku, quantity):
            result = original(sku, quantity)
            if sku == "345678":
                self.hass.http.errors.append(TimeoutError())
            return result

        self.upstream.cart.set_cart_quantity.side_effect = disconnect
        await self.start()
        self.assertEqual(set(self.saved["tracked"]), {"u1", "u2"})
        self.change(None)
        await self.advance(599)
        self.assertEqual(self.hass.http.paths.count("/api/orders/bought-items"), 1)
        await self.advance(1)
        self.assertEqual(self.hass.http.paths.count("/api/orders/bought-items"), 2)
        self.assertEqual(self.upstream.cart.set_cart_quantity.call_count, 2)

    async def test_no_write_after_row_renamed_during_cart_read(self):
        def rename():
            self.active["u1"] = "Арбуз"
            self.change(None)
            return {"items": []}

        self.upstream.cart.get_cart.side_effect = rename
        await self.start()
        self.assertFalse(self.cart)
        self.assertEqual(self.searches, ["Бананы", "Арбуз"])

    async def test_old_delivery_does_not_clear_new_request(self):
        self.purchases.append({"sku": "234567", "received": True, "order_number": "old"})
        await self.start()
        self.change(None)
        await self.drain()
        self.assertIn("u1", self.active)
        self.purchases[0].update(received=False, order_number="new")
        self.change(None)
        await self.drain()
        self.assertIn("u1", self.active)
        self.purchases[0]["received"] = True
        self.change(None)
        await self.drain()
        self.assertFalse(self.active)
        self.assertFalse(self.saved["tracked"])

    async def test_failed_cart_writes_and_confirmed_removal_across_reload(self):
        writes = self.upstream.cart.set_cart_quantity
        writes.side_effect = lambda *args: {"ok": False}
        await self.start()
        self.assertFalse(self.saved)
        writes.side_effect = self.set_quantity
        self.change(None)
        await self.drain()
        self.completed, self.active = self.active, {}
        writes.side_effect = lambda *args: {"ok": False}
        self.change(None)
        await self.drain()
        self.assertIn("u1", self.saved["tracked"])
        writes.side_effect = self.set_quantity
        self.stop()
        await self.start()
        self.assertFalse(self.saved["tracked"])
        self.assertFalse(self.cart)
        self.stop()
        await self.start()
        self.assertEqual(writes.call_count, 4)

    async def test_shared_sku_kept_while_one_row_is_active(self):
        self.active["u2"] = "Бананы"
        await self.start()
        self.completed["u1"] = self.active.pop("u1")
        self.change(None)
        await self.drain()
        self.assertEqual(self.cart, {"234567": 1})
        self.assertEqual(set(self.saved["tracked"]), {"u2"})

    async def test_deferred_startup_and_late_todo_service(self):
        self.hass.is_running = False
        self.hass.services.has_service.return_value = False
        await self.start()
        self.assertFalse(self.hass.http.paths)
        self.hass.bus.async_listen_once.call_args.args[1](None)
        await self.drain()
        self.hass.services.has_service.return_value = True
        await self.advance()
        self.assertEqual(self.cart, {"234567": 1})
        self.stop()
        self.change(None)
        self.assertFalse(self.tasks)

    async def test_manual_service_reports_unconfirmed_cart_write(self):
        await self.integration.async_setup(self.hass, {})
        services = {call.args[1]: call.args[2] for call in self.hass.services.async_register.call_args_list}
        self.upstream.cart.set_cart_quantity.side_effect = lambda *args: {"ok": False}
        response = await services["add_to_cart"](SimpleNamespace(data={"sku": "123456", "quantity": 1}))
        self.assertFalse(response["added"])
        self.assertFalse(response["order_placed"])

    async def test_reported_rename_and_repeated_snapshot(self):
        await self.start()
        previous = list(self.hass.http.paths)
        self.report(None)
        await self.drain()
        self.assertEqual(self.hass.http.paths, previous + ["/api/recovery-status"])
        self.active["u1"] = "Бананы 3 шт"
        self.report(None)
        await self.drain()
        self.assertEqual(self.cart, {"234567": 3})
        self.assertEqual(self.saved["tracked"]["u1"]["requested_quantity"], 3)

    async def test_missing_entity_must_not_erase_tracking(self):
        await self.start()
        saved = deepcopy(self.saved)
        self.hass.states.get = lambda _: None
        self.change(None)
        await self.drain()
        self.assertEqual(self.saved, saved)

    async def test_absent_service_response_must_not_erase_tracking(self):
        await self.start()
        saved = deepcopy(self.saved)
        self.hass.services.async_call.side_effect = lambda *a, **k: {}
        self.change(None)
        await self.drain()
        self.assertEqual(self.saved, saved)

    async def test_legacy_tracking_and_rename_during_order_read(self):
        self.saved["tracked"] = {"u1": {"sku": "234567", "summary": "Бананы"}}

        def bought(**kwargs):
            self.active["u1"] = "Яблоки"
            return {"items": [{"sku": "234567", "received": True}]}

        self.upstream.catalog.bought_items.side_effect = bought
        await self.start()
        self.assertEqual(self.active, {"u1": "Яблоки"})
        self.upstream.cart.set_cart_quantity.assert_not_called()

    async def test_login_succeeds_after_pause_and_discards_old_favorites(self):
        self.bridge._ANTIBOT_BLOCKED = True
        self.bridge._OZON_STATE.update(login_required=True)
        self.bridge._FAVORITES_CACHE["items"] = [{"sku": "old"}]
        self.bridge._LOGIN_PENDING = "test"
        self.bridge._LOGIN_PENDING_AT = self.bridge.time.monotonic()
        self.upstream.session.submit_login_code = Mock(return_value=Product(signed_in=True))
        await self.start()
        response = await self.bridge.login_code(AsyncMock(json=AsyncMock(return_value={"code": "000000"})))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.bridge._FAVORITES_CACHE["items"], [])
        self.assertEqual((await self.api.async_recovery_status())["state"], "authenticated")
        await self.advance()
        self.assertEqual(self.cart, {"234567": 1})

    async def test_challenge_during_last_rating_cannot_lead_to_cart_change(self):
        def read(sku):
            if sku == "234567":
                raise RuntimeError("antibot challenge not passed")
            return self.cards[sku]

        self.upstream.catalog.product_details.side_effect = read
        await self.start()
        self.assertTrue((await self.api.async_recovery_status())["antibot_blocked"])
        await self.advance()
        self.assertEqual(self.searches, ["Бананы"])
        self.upstream.cart.get_cart.assert_not_called()
        self.upstream.cart.set_cart_quantity.assert_not_called()

    async def test_inventory_read_is_incomplete(self):
        self.upstream.cart.get_cart.side_effect = lambda: {"items": [], "total_items": 3}
        await self.start()
        self.upstream.cart.set_cart_quantity.assert_not_called()
        self.assertFalse(self.saved)

    async def test_failed_second_query_preserves_first_confirmation(self):
        self.active["u2"] = "Молоко"

        def search(path, limit):
            if self.searches:
                raise RuntimeError("[session_expired] signed out")
            return self.search(path, limit)

        self.upstream.catalog._paginate_tiles.side_effect = search
        await self.start()
        self.assertEqual(set(self.saved["tracked"]), {"u1"})
        self.assertEqual(self.cart, {"234567": 1})
        self.upstream.cart.set_cart_quantity.assert_called_once()

    async def test_unload_before_start_and_during_lookup(self):
        self.hass.is_running = False
        await self.start()
        self.stop()
        self.hass.bus.async_listen_once.return_value.assert_called_once()
        self.hass.bus.async_listen_once.call_args.args[1](None)
        self.assertFalse(self.tasks)
        self.hass.is_running = True
        entered = asyncio.Event()

        async def hold(query):
            entered.set()
            await asyncio.Event().wait()

        self.bridge._search_fresh_category = hold
        stop = await self.sync.async_start_shopping_list_sync(self.hass, self.entry)
        await asyncio.wait_for(entered.wait(), 1)
        stop()
        with self.assertRaises(asyncio.CancelledError):
            await self.drain()
        self.assertFalse(self.cart)
