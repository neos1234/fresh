"""Home Assistant Ingress UI and token-protected internal API for Ozon."""

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import time
import uuid
from pathlib import Path
import re

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse
from starlette.routing import Route
import uvicorn

from ozon_mcp.dependencies import get_session, run_blocking
from ozon_mcp.services import cart, catalog, favorites, session

_LOGGER = logging.getLogger("ozon_fresh_bridge")
_DATA = Path("/data")
_INGRESS_PORT = 8099
_INTERNAL_PORT = 8098
_INTERNAL_URL = "http://d367b204-ozon-fresh-bridge:8098"


def _load_api_token() -> str:
    """Create a private integration token once and keep it in add-on storage."""
    _DATA.mkdir(parents=True, exist_ok=True)
    path = _DATA / "api_token"
    if path.exists():
        token = path.read_text(encoding="utf-8").strip()
        if len(token) >= 40:
            return token
    token = secrets.token_urlsafe(48)
    path.write_text(token + "\n", encoding="utf-8")
    path.chmod(0o600)
    return token


_API_TOKEN = _load_api_token()

# One active Ozon login flow per Bridge process. A successful start stays pending
# until the OTP is accepted; repeated clicks must never trigger another SMS.
_LOGIN_LOCK = asyncio.Lock()
_LOGIN_PENDING: str | None = None
_LOGIN_PENDING_AT = 0.0
_LOGIN_PENDING_TTL_SECONDS = 300
_LOGIN_LAST_ATTEMPT: str | None = None
_LOGIN_LAST_ATTEMPT_AT = 0.0
_LOGIN_COOLDOWN_SECONDS = 60
_LOGIN_GUARD_FILE = _DATA / "login_guard.json"


def _save_login_guard() -> None:
    """Persist only hashed login identifiers and timestamps, never phone numbers."""
    last_attempt_wall = (
        time.time() - max(0.0, time.monotonic() - _LOGIN_LAST_ATTEMPT_AT)
        if _LOGIN_LAST_ATTEMPT_AT
        else 0.0
    )
    pending_wall = (
        time.time() - max(0.0, time.monotonic() - _LOGIN_PENDING_AT)
        if _LOGIN_PENDING_AT
        else 0.0
    )
    payload = {
        "pending_hash": _LOGIN_PENDING,
        "pending_at": pending_wall,
        "last_attempt_hash": _LOGIN_LAST_ATTEMPT,
        "last_attempt_at": last_attempt_wall,
    }
    temporary = _LOGIN_GUARD_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload), encoding="utf-8")
    temporary.chmod(0o600)
    temporary.replace(_LOGIN_GUARD_FILE)


def _restore_login_guard() -> None:
    """Restore OTP and retry cooldown after an add-on restart."""
    global _LOGIN_PENDING, _LOGIN_PENDING_AT
    global _LOGIN_LAST_ATTEMPT, _LOGIN_LAST_ATTEMPT_AT
    try:
        if not _LOGIN_GUARD_FILE.exists():
            return
        payload = json.loads(_LOGIN_GUARD_FILE.read_text(encoding="utf-8"))
        now_wall = time.time()
        pending_at = float(payload.get("pending_at", 0))
        pending_age = now_wall - pending_at
        if payload.get("pending_hash") and 0 <= pending_age < _LOGIN_PENDING_TTL_SECONDS:
            _LOGIN_PENDING = str(payload["pending_hash"])
            _LOGIN_PENDING_AT = time.monotonic() - pending_age
        last_at = float(payload.get("last_attempt_at", 0))
        last_age = now_wall - last_at
        if payload.get("last_attempt_hash") and 0 <= last_age < _LOGIN_COOLDOWN_SECONDS:
            _LOGIN_LAST_ATTEMPT = str(payload["last_attempt_hash"])
            _LOGIN_LAST_ATTEMPT_AT = time.monotonic() - last_age
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        _LOGGER.warning("Could not restore Ozon login guard state; starting with an empty guard")


_restore_login_guard()

PAGE = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Ozon Fresh</title><style>
body{font:16px system-ui;max-width:780px;margin:32px auto;padding:0 16px;color:#202124}
section{border:1px solid #ddd;border-radius:12px;padding:18px;margin:16px 0}
input,button{font:inherit;padding:10px;border:1px solid #aaa;border-radius:8px;margin:4px 0;max-width:100%}
input{width:min(420px,95%)}button{cursor:pointer;background:#f3f5f7}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f6f6f6;padding:12px;border-radius:8px}
small{color:#555}.danger{color:#9b1c1c}code{overflow-wrap:anywhere}
</style></head><body>
<h1>Ozon Fresh</h1>
<p>Авторизация обычного покупательского аккаунта Ozon. SMS-код вводится только в этом окне Home Assistant.</p>
<section><h2>1. Авторизация</h2>
<form id="login"><label>Телефон Ozon<br><input name="login" type="tel" autocomplete="tel" placeholder="+7..." required></label><br><button>Запросить код</button></form>
<form id="otp" hidden><label>Код из SMS<br><input name="code" inputmode="numeric" autocomplete="one-time-code" required></label><br><button>Подтвердить SMS-код</button></form><form id="email-otp" hidden><label>Второй код из письма Ozon<br><input name="code" inputmode="numeric" autocomplete="one-time-code" required></label><br><button>Подтвердить код из почты</button></form><button id="retry" hidden type="button">Код не пришёл? Запросить повторно</button>
<p id="status">Проверка сессии…</p></section>
<section><h2>2. Адрес и проверка Fresh</h2>
<p>Проверка адреса и карточки товара выполняется только на чтение. Адрес автоматически не меняется, корзина не затрагивается.</p>
<form id="address-check"><input name="address" value="Чертановская улица, 51к4, Москва" required><button>Проверить адрес</button></form>
<pre id="address-result">Адрес ещё не проверен</pre>
<form id="fresh-probe"><input name="sku" value="145923184" inputmode="numeric" required><button>Проверить карточку Fresh</button></form>
<pre id="fresh-result">Карточка ещё не проверена</pre></section>
<section><h2>2. Избранное</h2><button id="fav">Загрузить избранное</button><pre id="favorites">Пока не загружено</pre></section>
<section><h2>3. Поиск товара</h2><form id="search"><input name="q" placeholder="Например, молоко 3.2%" required><button>Найти</button></form><pre id="results">Введите запрос</pre></section>
<section><h2>4. Подключение интеграции Home Assistant</h2>
<p>В настройках интеграции укажите внутренний адрес:</p><pre>__INTERNAL_URL__</pre>
<p>API-токен (секретный, не отправляйте его в чаты и не публикуйте):</p><pre>__API_TOKEN__</pre>
<button id="copy">Скопировать токен</button>
</section>
<p class="danger"><b>Безопасность:</b> профиль браузера даёт доступ к аккаунту Ozon. Не делитесь им. Добавление в корзину доступно только отдельным действием Home Assistant после проверки товара. Оформление заказа отключено.</p>
<script>
const apiToken='__API_TOKEN__';
const $=id=>document.getElementById(id);
async function api(path,body){const r=await fetch(path,{method:body?'POST':'GET',headers:body?{'Content-Type':'application/json'}:{},body:body?JSON.stringify(body):undefined,credentials:'same-origin'});const d=await r.json();if(!r.ok){const err=Error(d.error||'Ошибка запроса');err.payload=d;err.status=r.status;throw err}return d}
function show(id,x){$(id).textContent=typeof x==='string'?x:JSON.stringify(x,null,2)}
async function status(){try{const d=await api('api/status');if(d.signed_in){$('login').hidden=true;$('otp').hidden=true;show('status','Вход выполнен. Аккаунт: '+(d.user_id||'подтверждён'));}else{show('status','Не авторизован. '+(d.detail||''));}}catch(e){show('status',e.message)}}
$('login').onsubmit=async e=>{e.preventDefault();const form=e.currentTarget;const button=form.querySelector('button');button.disabled=true;show('status','Отправляю один запрос в Ozon…');try{const d=await api('api/login/start',{login:form.login.value});$('otp').hidden=false;$('retry').hidden=false;show('status',d.already_pending?'Код уже запрашивался. Повторно SMS не отправляли — введите ранее полученный код.':'Ozon перешёл к подтверждению ('+d.channel+'). Введите полученный SMS-код.');}catch(x){$('otp').hidden=true;show('status',x.message);}finally{button.disabled=false}};
$('retry').onclick=async()=>{const button=$('retry');button.disabled=true;show('status','Проверяю, можно ли запросить новый код…');try{const d=await api('api/login/start',{login:$('login').elements.login.value,retry:true});$('otp').hidden=false;$('retry').hidden=false;show('status',d.already_pending?'Предыдущий запрос ещё активен.':'Повторный запрос кода отправлен Ozon.');}catch(x){show('status',x.message)}finally{button.disabled=false}};
async function submitCode(formId,kind){const form=$(formId);const button=form.querySelector('button');const code=form.querySelector('input[name="code"]').value.trim();button.disabled=true;show('status',kind==='email'?'Проверяю код из письма…':'Проверяю SMS-код…');try{const d=await api('api/login/code',{code});if(d.signed_in){show('status','Вход выполнен. Аккаунт: '+(d.user_id||'подтверждён'));$('otp').hidden=true;$('email-otp').hidden=true;$('retry').hidden=true;$('login').hidden=true;}else{show('status','Ozon пока не подтвердил вход: '+(d.detail||'проверьте код'));}}catch(x){if(x.payload&&x.payload.next_step_required){$('otp').hidden=true;$('email-otp').hidden=false;$('email-otp').querySelector('input[name="code"]').value='';show('status','SMS-код отправлен. Ozon запросил второй код — проверьте почту и введите его в отдельное поле. '+(x.payload.detail||x.message));}else{show('status',x.message)}}finally{button.disabled=false}}$('otp').onsubmit=async e=>{e.preventDefault();await submitCode('otp','sms')};$('email-otp').onsubmit=async e=>{e.preventDefault();await submitCode('email-otp','email')};
$('address-check').onsubmit=async e=>{e.preventDefault();try{const current=await api('api/address');const suggested=await api('api/address/suggest',{query:e.target.address.value});show('address-result',{current_address:current.address,suggestions:suggested.suggestions,notice:'Подсказки получены. Ничего не выбрано и не сохранено.'})}catch(x){show('address-result',x.message)}};
$('fresh-probe').onsubmit=async e=>{e.preventDefault();try{show('fresh-result',await api('api/fresh/product/'+encodeURIComponent(e.target.sku.value)))}catch(x){show('fresh-result',x.message)}};
$('fav').onclick=async()=>{try{show('favorites',await api('api/favorites'))}catch(e){show('favorites',e.message)}};
$('search').onsubmit=async e=>{e.preventDefault();try{show('results',await api('api/search',{query:e.target.q.value}))}catch(x){show('results',x.message)}};
$('copy').onclick=async()=>{await navigator.clipboard.writeText(apiToken);$('copy').textContent='Токен скопирован'};
status();
</script></body></html>""".replace("__API_TOKEN__", _API_TOKEN).replace("__INTERNAL_URL__", _INTERNAL_URL)


def _dump(value):
    """Convert upstream DTOs and nested values into JSON-safe primitives."""
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if hasattr(value, "dict") and callable(value.dict):
        return value.dict()
    if isinstance(value, dict):
        return {str(key): _dump(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_dump(item) for item in value]
    if hasattr(value, "value") and value.__class__.__module__ == "enum":
        return value.value
    return value


def _normalise(value: str) -> str:
    return " ".join(re.findall(r"[a-zа-яё0-9]+", value.casefold()))


def _normalise_phone(value: str) -> str:
    """Return the ten national digits; Ozon's phone form already supplies +7."""
    raw = re.sub(r"\D", "", value)
    if raw.startswith("8") and len(raw) == 11:
        raw = raw[1:]
    elif raw.startswith("7") and len(raw) == 11:
        raw = raw[1:]
    elif len(raw) == 10:
        pass
    else:
        return ""
    return raw


_MATCH_STOP_WORDS = {
    "для", "и", "или", "в", "во", "на", "с", "со", "по", "к", "из",
    "от", "до", "без", "при", "под", "над", "за", "это", "тот",
}


def _content_tokens(value: str) -> set[str]:
    """Keep product-bearing words; discard short words and common prepositions."""
    return {
        token for token in _normalise(value).split()
        if len(token) >= 3 and token not in _MATCH_STOP_WORDS
    }


def _similarity(query: str, title: str | None) -> float:
    """Measure query-token coverage, not character resemblance.

    Character-level similarity produced false positives such as matching
    'оливковое масло для жарки' with 'Подушка для шеи' via the word 'для'.
    Prefix matching tolerates simple Russian inflections without allowing
    unrelated products into the favorites shortlist.
    """
    query_tokens = _content_tokens(query)
    title_tokens = _content_tokens(title or "")
    if not query_tokens or not title_tokens:
        return 0.0

    matched = sum(
        1 for token in query_tokens
        if any(
            token == candidate
            or (
                min(len(token), len(candidate)) >= 5
                and (token.startswith(candidate) or candidate.startswith(token))
            )
            for candidate in title_tokens
        )
    )
    return matched / len(query_tokens)


async def _status_payload():
    result = await run_blocking(session.session_status)
    return _dump(result)


async def _favorites_payload():
    items = await run_blocking(lambda: favorites.list_favorites(limit=100))
    return {"items": _dump(items), "count": len(items)}


async def _search_payload(query: str):
    items = await run_blocking(lambda: catalog.search(query=query, sort="rating", limit=12))
    return {"items": _dump(items), "count": len(items)}


async def home(request: Request):
    return HTMLResponse(PAGE)


async def status_route(request: Request):
    try:
        return JSONResponse(await _status_payload())
    except Exception as err:
        _LOGGER.warning("Ozon session status failed: %s", err)
        return JSONResponse({"signed_in": False, "detail": str(err)}, status_code=503)


async def login_start(request: Request):
    """Start one OTP flow; suppress duplicate clicks and rapid retries."""
    global _LOGIN_PENDING, _LOGIN_PENDING_AT, _LOGIN_LAST_ATTEMPT, _LOGIN_LAST_ATTEMPT_AT
    try:
        body = await request.json()
        login = str(body.get("login", "")).strip()
        retry_requested = body.get("retry") is True
        if not login or len(login) > 80:
            return JSONResponse({"error": "Укажите номер телефона Ozon"}, status_code=400)
        if "@" not in login:
            # Ozon's phone widget displays a fixed +7 prefix; pass only the
            # national part or the form receives +7 twice and rejects it.
            login = _normalise_phone(login)
            if not login:
                return JSONResponse({"error": "Введите российский номер: 10 цифр или +7XXXXXXXXXX"}, status_code=400)
        login_key = hashlib.sha256(login.casefold().encode("utf-8")).hexdigest()

        async with _LOGIN_LOCK:
            if _LOGIN_PENDING and time.monotonic() - _LOGIN_PENDING_AT >= _LOGIN_PENDING_TTL_SECONDS:
                _LOGGER.info("Previous Ozon OTP flow expired; allowing a fresh login request")
                _LOGIN_PENDING = None
                _LOGIN_PENDING_AT = 0.0
                _save_login_guard()

            if _LOGIN_PENDING and retry_requested and hmac.compare_digest(_LOGIN_PENDING, login_key):
                pending_age = time.monotonic() - _LOGIN_PENDING_AT
                if pending_age < 90:
                    remaining = max(1, int(90 - pending_age))
                    return JSONResponse({"error": f"Повторный запрос будет доступен через {remaining} сек."}, status_code=429)
                _LOGGER.info("Explicit Ozon code resend requested after cooldown")
                _LOGIN_PENDING = None
                _LOGIN_PENDING_AT = 0.0
                _save_login_guard()

            if _LOGIN_PENDING:
                if hmac.compare_digest(_LOGIN_PENDING, login_key):
                    return JSONResponse({
                        "ok": True,
                        "already_pending": True,
                        "channel": "почта" if "@" in login else "телефон",
                        "detail": "Код уже запрошен; повторная отправка отключена до завершения входа.",
                    })
                return JSONResponse({
                    "error": "Уже ожидается подтверждение предыдущего входа. Введите полученный код; новый запрос не отправлялся."
                }, status_code=409)

            now = time.monotonic()
            if _LOGIN_LAST_ATTEMPT == login_key and now - _LOGIN_LAST_ATTEMPT_AT < _LOGIN_COOLDOWN_SECONDS:
                remaining = max(1, int(_LOGIN_COOLDOWN_SECONDS - (now - _LOGIN_LAST_ATTEMPT_AT)))
                return JSONResponse({
                    "error": f"Повторный запрос временно заблокирован. Подождите {remaining} сек. — это защита от нескольких SMS."
                }, status_code=429)

            _LOGIN_LAST_ATTEMPT = login_key
            _LOGIN_LAST_ATTEMPT_AT = now
            _save_login_guard()
            step = await run_blocking(lambda: session.start_login(login))
            _LOGIN_PENDING = login_key
            _LOGIN_PENDING_AT = time.monotonic()
            _save_login_guard()
            channel = "почта" if "@" in login else "телефон"
            return JSONResponse({
                "ok": True,
                "already_pending": False,
                "channel": channel,
                "detail": getattr(step, "detail", None),
                "step": _dump(step),
            })
    except Exception as err:
        _LOGGER.warning("Ozon login start failed: %s", err)
        return JSONResponse({"error": str(err)}, status_code=400)


async def login_code(request: Request):
    """Accept an OTP only after a successful login-start request."""
    global _LOGIN_PENDING, _LOGIN_PENDING_AT
    try:
        body = await request.json()
        code = str(body.get("code", "")).strip()
        if not code.isdigit() or not 4 <= len(code) <= 8:
            return JSONResponse({"error": "Проверьте одноразовый код"}, status_code=400)

        async with _LOGIN_LOCK:
            if _LOGIN_PENDING and time.monotonic() - _LOGIN_PENDING_AT >= _LOGIN_PENDING_TTL_SECONDS:
                _LOGIN_PENDING = None
                _LOGIN_PENDING_AT = 0.0
                _save_login_guard()
                return JSONResponse({
                    "error": "Срок действия запроса кода истёк. Запросите новый код."
                }, status_code=409)
            if not _LOGIN_PENDING:
                return JSONResponse({
                    "error": "Сначала запросите код. Форма подтверждения без активного запроса заблокирована."
                }, status_code=409)
            try:
                result = await run_blocking(lambda: session.submit_login_code(code))
            except Exception as err:
                error_text = str(err)
                if "OZON_STEP_PENDING:" in error_text:
                    # Keep the same browser challenge alive: Ozon may have
                    # switched from phone OTP to an email/identity step.
                    detail = error_text.split(":", 1)[1].strip()
                    _LOGGER.warning("Ozon requested an additional verification step: %s", detail)
                    return JSONResponse({
                        "error": detail,
                        "detail": detail,
                        "next_step_required": True,
                    }, status_code=409)
                # For other failures, require a deliberate fresh login start.
                _LOGIN_PENDING = None
                _LOGIN_PENDING_AT = 0.0
                _LOGIN_LAST_ATTEMPT = None
                _LOGIN_LAST_ATTEMPT_AT = 0.0
                _save_login_guard()
                _LOGGER.warning("Ozon login completion failed: %s", error_text)
                return JSONResponse({
                    "error": error_text or "Ozon не подтвердил вход. Запросите новый код только после проверки состояния."
                }, status_code=400)
            payload = _dump(result)
            if result.signed_in:
                _LOGIN_PENDING = None
                _LOGIN_PENDING_AT = 0.0
                _save_login_guard()
                return JSONResponse(payload)
            detail = getattr(result, "detail", None) or "Код Ozon не принят. Запросите новый код через «Запросить код»."
            # A negative OTP result invalidates the current challenge.
            _LOGIN_PENDING = None
            _LOGIN_PENDING_AT = 0.0
            _LOGIN_LAST_ATTEMPT = None
            _LOGIN_LAST_ATTEMPT_AT = 0.0
            _save_login_guard()
            payload.setdefault("detail", detail)
            payload.setdefault("error", detail)
            return JSONResponse(payload, status_code=400)
    except Exception as err:
        _LOGGER.warning("Ozon login completion failed: %s", err)
        return JSONResponse({"error": str(err)}, status_code=400)



def _decode_state(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return value
    return value


def _address_from_page(data):
    states = data.get("widgetStates") or {}
    for key, raw in states.items():
        if "addressBookBarWeb" not in key:
            continue
        state = _decode_state(raw)
        if not isinstance(state, dict):
            continue
        cell = state.get("customCell") or {}
        texts = []
        for part in cell.get("cells") or []:
            text = (part.get("button") or {}).get("text") or (part.get("text") or {}).get("text")
            if text:
                texts.append(str(text).replace(" •", "").strip())
        if texts:
            return " • ".join(texts)
    return None


async def address_status_route(request: Request):
    """Read the delivery-address label from Ozon's account header; no writes."""
    try:
        data = await run_blocking(lambda: get_session().fetch("/my/main"))
        return JSONResponse({
            "address": _address_from_page(data),
            "page_type": (data.get("pageInfo") or {}).get("pageType"),
            "source": "Ozon account header",
            "read_only": True,
        })
    except Exception as err:
        _LOGGER.warning("Ozon address status read failed: %s", err)
        return JSONResponse({"error": str(err)}, status_code=503)


async def address_suggest_route(request: Request):
    """Resolve an address to Ozon map coordinates; does not select or save it."""
    try:
        body = await request.json()
        query = str(body.get("query", "")).strip()
        if not query or len(query) > 200:
            return JSONResponse({"error": "Введите адрес длиной до 200 символов"}, status_code=400)
        payload = {
            "clientName": "ozonWeb",
            "query": query,
            "count": 5,
            "lang": "ru",
            "removeDisallowedCountries": True,
            "requestSessionId": str(uuid.uuid4()),
            "preferredProviders": ["maps_selfsuggest_vector_misspell_v6", "yandex"],
        }
        result = await run_blocking(lambda: get_session().action("suggest", payload))
        suggestions = []
        for item in result.get("suggestions") or []:
            address = item.get("displayAddressValue")
            point = ((item.get("address") or {}).get("geometry") or {}).get("point")
            if address and isinstance(point, dict):
                suggestions.append({"address": address, "point": point})
        return JSONResponse({"suggestions": suggestions, "count": len(suggestions), "read_only": True})
    except Exception as err:
        _LOGGER.warning("Ozon address suggestion failed: %s", err)
        return JSONResponse({"error": str(err)}, status_code=503)


def _find_delivery_descriptor(value):
    """Find Ozon's lazy webDelivery widget descriptor in a product layout."""
    if isinstance(value, dict):
        if value.get("component") == "webDelivery" and value.get("asyncData") and value.get("stateId"):
            return {"state_id": str(value["stateId"]), "async_data": value["asyncData"]}
        for child in value.values():
            found = _find_delivery_descriptor(child)
            if found:
                return found
    elif isinstance(value, list):
        for child in value:
            found = _find_delivery_descriptor(child)
            if found:
                return found
    return None


def _delivery_summary(value):
    """Keep delivery/warehouse facts while avoiding unrelated page payloads."""
    if not isinstance(value, dict):
        return {"raw_type": type(value).__name__}
    state = value.get("state")
    if isinstance(state, str):
        state = _decode_state(state)
    if not isinstance(state, dict):
        state = value
    sections = state.get("sections")
    return {
        "state_keys": list(state.keys()),
        "sections": sections if isinstance(sections, list) else None,
        "return_info": state.get("returnInfo"),
        "top_level_keys": list(value.keys()),
    }


async def fresh_product_probe_route(request: Request):
    """Read a product page and its lazy delivery/warehouse widget; never changes cart."""
    sku = str(request.path_params.get("sku", "")).strip()
    if not sku.isdigit():
        return JSONResponse({"error": "SKU должен содержать только цифры"}, status_code=400)
    try:
        path = f"/product/{sku}/?miniapp=supermarket"
        data = await run_blocking(lambda: get_session().fetch(path))
        states = data.get("widgetStates") or {}
        decoded = {key: _decode_state(value) for key, value in states.items()}
        def pick(prefix):
            return next((value for key, value in decoded.items() if key.startswith(prefix)), None)
        heading = pick("webProductHeading") or {}
        price = pick("webPrice") or {}
        sticky = pick("webStickyProducts") or {}
        add = pick("webAddToCart") or {}
        descriptor = _find_delivery_descriptor(data.get("layout") or [])
        delivery = None
        delivery_error = None
        if descriptor:
            try:
                delivery_result = await run_blocking(
                    lambda: get_session().widget_state(descriptor["state_id"], descriptor["async_data"])
                )
                delivery = _delivery_summary(delivery_result)
            except Exception as err:
                delivery_error = str(err)
        relevant = {
            key: value
            for key, value in decoded.items()
            if any(word in key.casefold() for word in ("product", "price", "delivery", "cart", "button"))
        }
        return JSONResponse({
            "sku": sku,
            "request_path": path,
            "page_info": data.get("pageInfo"),
            "title": heading.get("title") if isinstance(heading, dict) else None,
            "price": {
                "card": price.get("cardPrice") if isinstance(price, dict) else None,
                "regular": price.get("price") if isinstance(price, dict) else None,
                "old": price.get("originalPrice") if isinstance(price, dict) else None,
                "available": price.get("isAvailable") if isinstance(price, dict) else None,
            },
            "seller": (sticky.get("seller") if isinstance(sticky, dict) else None),
            "in_cart": (add.get("firstButton") or {}).get("isInCart") if isinstance(add, dict) else None,
            "delivery_widget_found": bool(descriptor),
            "delivery_widget": delivery,
            "delivery_widget_error": delivery_error,
            "widget_names": list(states.keys()),
            "relevant_widgets": relevant,
            "read_only": True,
            "cart_changed": False,
            "order_placed": False,
        })
    except Exception as err:
        _LOGGER.warning("Ozon Fresh product probe failed for %s: %s", sku, err)
        return JSONResponse({"error": str(err)}, status_code=503)


async def favorites_route(request: Request):
    try:
        return JSONResponse(await _favorites_payload())
    except Exception as err:
        _LOGGER.warning("Ozon favorites read failed: %s", err)
        return JSONResponse({"error": str(err)}, status_code=503)


async def search_route(request: Request):
    try:
        body = await request.json()
        query = str(body.get("query", "")).strip()
        if not query or len(query) > 160:
            return JSONResponse({"error": "Введите запрос длиной до 160 символов"}, status_code=400)
        return JSONResponse(await _search_payload(query))
    except Exception as err:
        _LOGGER.warning("Ozon catalog search failed: %s", err)
        return JSONResponse({"error": str(err)}, status_code=503)


async def product_route(request):
    """Read the full product card, including variants and characteristics."""
    sku = str(request.path_params.get("sku", "")).strip()
    if not sku.isdigit():
        return JSONResponse({"error": "SKU должен содержать только цифры"}, status_code=400)
    try:
        product = await run_blocking(lambda: catalog.product_details(sku))
        return JSONResponse(_dump(product))
    except Exception as err:
        _LOGGER.warning("Ozon product details failed: %s", err)
        return JSONResponse({"error": str(err)}, status_code=503)


async def add_cart_route(request: Request):
    """Add explicitly selected SKUs to the cart; checkout stays disabled."""
    try:
        body = await request.json()
        items = body.get("items", [])
        if not isinstance(items, list) or not 1 <= len(items) <= 100:
            return JSONResponse({"error": "items должен содержать от 1 до 100 товаров"}, status_code=400)
        results = []
        for item in items:
            sku = str(item.get("sku", "")).strip()
            quantity = item.get("quantity")
            if not sku.isdigit() or not isinstance(quantity, int) or not 1 <= quantity <= 99:
                return JSONResponse({"error": "Для каждого товара нужны числовой SKU и количество от 1 до 99"}, status_code=400)
            result = await run_blocking(lambda s=sku, q=quantity: cart.set_cart_quantity(s, q))
            results.append({"sku": sku, **_dump(result)})
        return JSONResponse({"items": results, "count": len(results), "order_placed": False})
    except Exception as err:
        _LOGGER.warning("Ozon cart update failed: %s", err)
        return JSONResponse({"error": str(err)}, status_code=503)


async def match_route(request: Request):
    try:
        body = await request.json()
        names = body.get("items", [])
        if not isinstance(names, list) or len(names) > 100:
            return JSONResponse({"error": "items должен быть списком до 100 позиций"}, status_code=400)
        clean_names = [str(name).strip()[:160] for name in names if str(name).strip()]
        if not clean_names:
            return JSONResponse({"matches": [], "count": 0})
        favorite_items = await run_blocking(lambda: favorites.list_favorites(limit=100))
        output = []
        for name in clean_names:
            ranked = sorted(
                ((_similarity(name, item.title), item) for item in favorite_items),
                key=lambda pair: pair[0],
                reverse=True,
            )
            favorite_hits = [item for score, item in ranked if score >= 0.5][:5]
            if favorite_hits:
                output.append({
                    "query": name,
                    "source": "favorites",
                    "candidates": [_dump(item) for item in favorite_hits],
                })
            else:
                found = await run_blocking(lambda n=name: catalog.search(query=n, sort="rating", limit=8))
                output.append({
                    "query": name,
                    "source": "rating",
                    "candidates": [_dump(item) for item in found[:5]],
                })
        return JSONResponse({"matches": output, "count": len(output)})
    except Exception as err:
        _LOGGER.warning("Ozon item matching failed: %s", err)
        return JSONResponse({"error": str(err)}, status_code=503)


async def health(request: Request):
    return PlainTextResponse("ok")


class IngressOnly:
    """Accept the UI only from the Home Assistant Supervisor ingress proxy."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            client = scope.get("client")
            if not client or client[0] != "172.30.32.2":
                response = JSONResponse({"error": "Ingress access only"}, status_code=403)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


class TokenRequired:
    """Protect the private integration API on the add-on network."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            client = scope.get("client")
            if not client or client[0] != "172.30.32.1":
                response = JSONResponse({"error": "Home Assistant Core access only"}, status_code=403)
                await response(scope, receive, send)
                return
            headers = dict(scope.get("headers", []))
            supplied = headers.get(b"authorization", b"").decode("latin1")
            expected = "Bearer " + _API_TOKEN
            if not hmac.compare_digest(supplied, expected):
                response = JSONResponse({"error": "Unauthorized"}, status_code=401)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


ingress_app = Starlette(routes=[
    Route("/", home, methods=["GET"]),
    Route("/api/status", status_route, methods=["GET"]),
    Route("/api/login/start", login_start, methods=["POST"]),
    Route("/api/login/code", login_code, methods=["POST"]),
    Route("/api/favorites", favorites_route, methods=["GET"]),
    Route("/api/search", search_route, methods=["POST"]),
    Route("/api/address", address_status_route, methods=["GET"]),
    Route("/api/address/suggest", address_suggest_route, methods=["POST"]),
    Route("/api/fresh/product/{sku:str}", fresh_product_probe_route, methods=["GET"]),
    Route("/health", health, methods=["GET"]),
])

internal_app = Starlette(routes=[
    Route("/api/status", status_route, methods=["GET"]),
    Route("/api/favorites", favorites_route, methods=["GET"]),
    Route("/api/search", search_route, methods=["POST"]),
    Route("/api/match", match_route, methods=["POST"]),
    Route("/api/product/{sku:str}", product_route, methods=["GET"]),
    Route("/api/address", address_status_route, methods=["GET"]),
    Route("/api/address/suggest", address_suggest_route, methods=["POST"]),
    Route("/api/fresh/product/{sku:str}", fresh_product_probe_route, methods=["GET"]),
    Route("/api/cart/add", add_cart_route, methods=["POST"]),
    Route("/health", health, methods=["GET"]),
])


async def _serve():
    ingress_config = uvicorn.Config(IngressOnly(ingress_app), host="0.0.0.0", port=_INGRESS_PORT, log_level="info")
    internal_config = uvicorn.Config(TokenRequired(internal_app), host="0.0.0.0", port=_INTERNAL_PORT, log_level="warning")
    await asyncio.gather(
        uvicorn.Server(ingress_config).serve(),
        uvicorn.Server(internal_config).serve(),
    )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_serve())
