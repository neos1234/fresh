"""Home Assistant Ingress UI and token-protected internal API for Ozon."""

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import shutil
import time
from pathlib import Path
from urllib.parse import quote
import re
import random

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Route
import uvicorn

from ozon_mcp.dependencies import get_session, run_blocking
from ozon_mcp.services import cart, catalog, favorites, session

_LOGGER = logging.getLogger("ozon_fresh_bridge")
_DATA = Path("/data")
_INGRESS_PORT = 8099
_INTERNAL_PORT = 8098
_INTERNAL_URL = "http://d367b204-ozon-fresh-bridge:8098"

_ANTIBOT_BLOCKED = False
_MANUAL_REVIEW = False
_ANTIBOT_GUARD_FILE = _DATA / "antibot_guard.json"
_OZON_LOCK = asyncio.Lock()
_OZON_STATE_FILE = _DATA / "ozon_state.json"
_OZON_STATE = {"state": "unknown", "checked_at": 0, "diagnostics": {}}

def _save_ozon_state():
    """A diagnostic write failure must not turn a successful cart update into an error."""
    try:
        _write_ozon_state()
    except (OSError, TypeError, ValueError):
        _LOGGER.warning("Could not save local Ozon state")


def _write_ozon_state():
    _DATA.mkdir(parents=True, exist_ok=True)
    temporary = _OZON_STATE_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(_OZON_STATE, ensure_ascii=False), encoding="utf-8")
    temporary.chmod(0o600)
    temporary.replace(_OZON_STATE_FILE)

def _load_ozon_state():
    try:
        if _OZON_STATE_FILE.exists():
            saved = json.loads(_OZON_STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                _OZON_STATE.update(saved)
    except (OSError, ValueError, TypeError):
        _LOGGER.warning("Could not load saved Ozon diagnostic state")

_load_ozon_state()


class AntibotPausedError(RuntimeError):
    """Local circuit-breaker response; no request was sent to Ozon."""



def _restore_antibot_guard() -> None:
    """Restore the manual circuit-breaker state across Bridge restarts."""
    global _ANTIBOT_BLOCKED
    try:
        if _ANTIBOT_GUARD_FILE.exists():
            payload = json.loads(_ANTIBOT_GUARD_FILE.read_text(encoding="utf-8"))
            legacy_deadline = float(payload.get("blocked_until", 0))
            _ANTIBOT_BLOCKED = bool(payload.get("blocked", False)) or legacy_deadline > time.time()
            if _ANTIBOT_BLOCKED:
                _LOGGER.warning("Restored Ozon antibot lock; upstream requests stay paused until manual retry")
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        _LOGGER.warning("Could not restore Ozon antibot guard state")


def _save_antibot_guard() -> None:
    """Persist only the circuit-breaker flag, never account data."""
    temporary = _ANTIBOT_GUARD_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps({"blocked": True, "blocked_at": int(time.time())}), encoding="utf-8")
    temporary.chmod(0o600)
    temporary.replace(_ANTIBOT_GUARD_FILE)


def _clear_antibot_guard() -> None:
    """Clear the local pause only after successful session verification."""
    global _ANTIBOT_BLOCKED
    _ANTIBOT_BLOCKED = False
    _ANTIBOT_GUARD_FILE.unlink(missing_ok=True)


_restore_antibot_guard()

_FAVORITES_CACHE_FILE = _DATA / "favorites_cache.json"
_FAVORITES_CACHE_TTL_SECONDS = 30 * 60
_FAVORITES_CACHE_LOCK = asyncio.Lock()
_FAVORITES_CACHE = {"updated_at": 0.0, "items": []}


def _read_favorites_cache():
    """Load the last successful favorites snapshot from add-on storage."""
    global _FAVORITES_CACHE
    try:
        if _FAVORITES_CACHE_FILE.exists():
            payload = json.loads(_FAVORITES_CACHE_FILE.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and isinstance(payload.get("items"), list):
                _FAVORITES_CACHE = {
                    "updated_at": float(payload.get("updated_at", 0)),
                    "items": payload["items"],
                }
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        _LOGGER.warning("Could not read cached Ozon favorites")


_read_favorites_cache()


def _reset_favorites_cache():
    """Do not carry favorites across account changes."""
    global _FAVORITES_CACHE
    _FAVORITES_CACHE = {"updated_at": 0.0, "items": []}
    _FAVORITES_CACHE_FILE.unlink(missing_ok=True)


async def _get_favorites_cached():
    """Return local favorites; refresh from Ozon no more than once per 30 minutes."""
    global _FAVORITES_CACHE
    cached_items = _FAVORITES_CACHE["items"]
    age = time.time() - _FAVORITES_CACHE["updated_at"]
    if _FAVORITES_CACHE["updated_at"] > 0 and age < _FAVORITES_CACHE_TTL_SECONDS:
        return cached_items

    async with _FAVORITES_CACHE_LOCK:
        cached_items = _FAVORITES_CACHE["items"]
        age = time.time() - _FAVORITES_CACHE["updated_at"]
        if _FAVORITES_CACHE["updated_at"] > 0 and age < _FAVORITES_CACHE_TTL_SECONDS:
            return cached_items
        try:
            upstream_items = await _run_ozon(lambda: favorites.list_favorites(limit=100))
            snapshot = [_dump(item) for item in upstream_items]
            _DATA.mkdir(parents=True, exist_ok=True)
            temporary = _FAVORITES_CACHE_FILE.with_suffix(".tmp")
            temporary.write_text(
                json.dumps({"updated_at": time.time(), "items": snapshot}, ensure_ascii=False),
                encoding="utf-8",
            )
            temporary.chmod(0o600)
            temporary.replace(_FAVORITES_CACHE_FILE)
            _FAVORITES_CACHE = {"updated_at": time.time(), "items": snapshot}
            _LOGGER.info("Refreshed local Ozon favorites cache: %s items", len(snapshot))
            return snapshot
        except AntibotPausedError:
            _LOGGER.info("Favorites refresh skipped: local circuit breaker is open; using cached snapshot (%s items)", len(cached_items))
            return cached_items
        except Exception:
            if _ANTIBOT_BLOCKED or _OZON_STATE.get("login_required"):
                raise
            if _FAVORITES_CACHE["updated_at"] > 0:
                _LOGGER.warning("Favorites refresh failed; using last local snapshot (%s items)", len(cached_items))
                return cached_items
            raise


# Be deliberately gentle with Ozon: every upstream operation, including reads
# and cart updates, is separated by at least ten seconds.
_OZON_MIN_INTERVAL_SECONDS = 10.0
_LAST_OZON_REQUEST_AT = 0.0

# Shopping-list catalog searches are deliberately spaced out to reduce upstream load.
_FRESH_SEARCH_MIN_INTERVAL_SECONDS = 15.0
_FRESH_SEARCH_MAX_INTERVAL_SECONDS = 21.0
_FRESH_SEARCH_LOCK = asyncio.Lock()
_LAST_FRESH_SEARCH_AT = 0.0


def _login_pending():
    return bool(_LOGIN_PENDING and time.monotonic() - _LOGIN_PENDING_AT < _LOGIN_PENDING_TTL_SECONDS)


def _signed_in(result):
    return result.get("signed_in") if isinstance(result, dict) else getattr(result, "signed_in", None)


def _confirm_session():
    global _MANUAL_REVIEW
    _MANUAL_REVIEW = False
    _clear_antibot_guard()
    _OZON_STATE.update(state="authenticated", login_required=False, checked_at=time.time(), diagnostics={})
    _save_ozon_state()


async def _run_ozon(operation, *, allow_when_blocked=False):
    """Serialize and rate-limit Ozon traffic; allow only explicit user login actions through a local pause."""
    global _ANTIBOT_BLOCKED, _LAST_OZON_REQUEST_AT
    async with _OZON_LOCK:
        if _ANTIBOT_BLOCKED and not allow_when_blocked:
            raise AntibotPausedError(
                "Local antibot circuit breaker is open; request was NOT sent to Ozon. "
                "Use the explicit retry button in the Bridge interface."
            )
        if not allow_when_blocked and (_OZON_STATE.get("login_required") or _login_pending()):
            raise RuntimeError("[session_expired] Войдите в Ozon через Bridge.")
        elapsed = time.monotonic() - _LAST_OZON_REQUEST_AT
        wait_seconds = _OZON_MIN_INTERVAL_SECONDS - elapsed
        if wait_seconds > 0:
            await asyncio.sleep(wait_seconds)
        _LAST_OZON_REQUEST_AT = time.monotonic()
        try:
            result = await run_blocking(operation)
            signed_in = _signed_in(result)
            state = "available"
            if signed_in is True or (signed_in is None and _OZON_STATE.get("state") == "authenticated"):
                state = "authenticated"
            elif signed_in is False:
                backup = result.get("backup_available") if isinstance(result, dict) else getattr(result, "backup_available", False)
                if not backup:
                    state = "auth_expired"
            _OZON_STATE.update(state=state, checked_at=time.time(), diagnostics={})
            _save_ozon_state()
            return result
        except Exception as err:
            name = type(err).__name__
            message = str(err)
            lowered = message.casefold()
            if "antibot challenge not passed" in lowered or "abt-challenge" in lowered:
                state = "antibot"
                _ANTIBOT_BLOCKED = True
                try:
                    _save_antibot_guard()
                except OSError:
                    _LOGGER.exception("Could not persist Ozon antibot guard")
                _LOGGER.error("Ozon antibot challenge confirmed by browser session; automatic upstream requests disabled")
            elif "sessionexpired" in name.casefold() or any(
                token in lowered for token in ("[session_expired]", "signed out", "anonymous")
            ):
                state = "auth_expired"
                _OZON_STATE["login_required"] = True
            elif any(token in (name + " " + lowered).casefold() for token in ("timeout", "connectionerror", "connecterror", "network")):
                state = "network_error"
            else:
                state = "upstream_error"
            diagnostics = {"error_type": name, "message": message[:300], "http_status": None, "url": None, "title": None, "body_excerpt": None}
            try:
                browser_session = await run_blocking(get_session)
                browser_data = getattr(browser_session, "_last_challenge", None) or {}
                if isinstance(browser_data, dict):
                    diagnostics.update({
                        key: browser_data.get(key)
                        for key in ("http_status", "url", "title", "body_excerpt")
                        if isinstance(browser_data.get(key), (int, str))
                    })
            except Exception:
                pass
            _OZON_STATE.update({"state": state, "checked_at": time.time(), "diagnostics": diagnostics})
            _save_ozon_state()
            _LOGGER.warning("Ozon operation failed (%s, %s)", state, name)
            if state == "auth_expired":
                raise RuntimeError("[session_expired] Войдите в Ozon через Bridge.") from err
            raise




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
    """Restore only the resend cooldown; an OTP browser frame cannot survive a process restart."""
    global _LOGIN_LAST_ATTEMPT, _LOGIN_LAST_ATTEMPT_AT
    try:
        if not _LOGIN_GUARD_FILE.exists():
            return
        payload = json.loads(_LOGIN_GUARD_FILE.read_text(encoding="utf-8"))
        now_wall = time.time()

        # The pending marker used to be restored here, but the actual OzonID
        # iframe exists only in the live Chromium page. After an add-on restart
        # that page is gone, so accepting the old marker leads to
        # "OzonID login frame never appeared" when the user submits the SMS code.
        if payload.get("pending_hash"):
            _LOGGER.info("Discarding pending Ozon OTP after restart; request a fresh code")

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
<p>Список покупок Home Assistant сохраняется локально. При блокировке со стороны Ozon Bridge останавливает автоматические обращения и не меняет список.</p>
<section><h2>Доступ к Ozon</h2>
<p id="antibot-notice" class="danger" hidden>Ozon отклонил запрос Bridge. Синхронизация приостановлена до подтверждения сессии.</p>
<p><a href="https://www.ozon.ru/category/supermarket-25000" target="_blank" rel="noopener noreferrer">Открыть официальный Ozon Fresh</a></p>
<button id="retry-ozon" type="button" hidden>Проверить подключение ещё раз</button><div id="challenge-panel" hidden><p>Ниже — окно Chromium самого Bridge. Нажимайте по изображению, чтобы вручную пройти проверку Ozon в этой же сессии.</p><img id="challenge-screen" alt="Окно Chromium Bridge" style="width:100%;max-width:683px;border:1px solid #888;cursor:crosshair"><p><input id="challenge-text" placeholder="Текст для активного поля"><button id="challenge-send" type="button">Ввести текст</button></p><button id="challenge-verify" type="button">Проверить результат</button><pre id="challenge-info"></pre></div>
<p>Чтобы отвязать аккаунт Ozon от этого дополнения, можно удалить сохранённый профиль авторизации. После этого потребуется войти заново.</p>
<button id="delete-profile" type="button" class="danger">Удалить профиль авторизации</button>
</section>
<section><h2>1. Авторизация</h2>
<form id="login"><label>Телефон Ozon<br><input name="login" type="tel" autocomplete="tel" placeholder="+7..." required></label><br><button>Запросить код</button></form>
<form id="otp" hidden><label>Код из SMS<br><input name="code" inputmode="numeric" autocomplete="one-time-code" required></label><br><button>Подтвердить SMS-код</button></form><form id="email-otp" hidden><label>Второй код из письма Ozon<br><input name="code" inputmode="numeric" autocomplete="one-time-code" required></label><br><button>Подтвердить код из почты</button></form><button id="retry" hidden type="button">Код не пришёл? Запросить повторно</button>
<p id="status">Проверка сессии…</p></section>

<section><h2>2. Избранное</h2><button id="fav">Загрузить избранное</button><pre id="favorites">Пока не загружено</pre></section>
<section><h2>3. Поиск товара</h2><form id="search"><input name="q" placeholder="Например, молоко 3.2%" required><button>Найти</button></form><pre id="results">Введите запрос</pre></section>
<section><h2>4. Подключение интеграции Home Assistant</h2>
<p>В настройках интеграции укажите внутренний адрес:</p><pre>__INTERNAL_URL__</pre>
<p>API-токен (секретный, не отправляйте его в чаты и не публикуйте):</p><pre>__API_TOKEN__</pre>
<button id="copy">Скопировать токен</button>
</section>
<p class="danger"><b>Безопасность:</b> профиль браузера даёт доступ к аккаунту Ozon. Не делитесь им. Интеграция автоматически добавляет товары из todo.shopping_list в корзину и убирает отмеченные позиции. Оформление заказа отключено.</p>
<script>
const apiToken='__API_TOKEN__';
const $=id=>document.getElementById(id);
async function api(path,body){const r=await fetch(path,{method:body?'POST':'GET',headers:body?{'Content-Type':'application/json'}:{},body:body?JSON.stringify(body):undefined,credentials:'same-origin'});const d=await r.json();if(!r.ok){const err=Error(d.error||'Ошибка запроса');err.payload=d;err.status=r.status;throw err}return d}
function show(id,x){$(id).textContent=typeof x==='string'?x:JSON.stringify(x,null,2)}
async function status(){try{const d=await api('api/status');if(d.antibot_blocked){$('antibot-notice').hidden=false;show('challenge-info',d.diagnostics||{});$('retry-ozon').hidden=false;$('login').hidden=false;show('status','Автоматические запросы остановлены. Ручная авторизация доступна отдельно; отправляйте запрос только по необходимости.');return;}if(d.signed_in){$('login').hidden=true;$('otp').hidden=true;show('status','Вход выполнен. Аккаунт: '+(d.user_id||'подтверждён'));}else{show('status','Не авторизован. '+(d.detail||''));}}catch(e){show('status',e.message)}}
$('delete-profile').onclick=async()=>{if(!confirm('Удалить сохранённый профиль Ozon? Сессия и cookies будут удалены с устройства дополнения. Для дальнейшей работы потребуется повторный вход.'))return;const b=$('delete-profile');b.disabled=true;show('status','Удаляю сохранённую авторизацию…');try{const d=await api('api/delete-profile',{});show('status',d.detail||'Профиль авторизации удалён.');$('login').hidden=false;$('otp').hidden=true;$('email-otp').hidden=true;$('retry').hidden=true;$('login').reset();}catch(e){show('status',e.message)}finally{b.disabled=false}};
let challengeTimer=null;
async function refreshChallenge(){ $('challenge-screen').src='api/challenge/screen?t='+Date.now(); }
$('retry-ozon').onclick=async()=>{const b=$('retry-ozon');b.disabled=true;show('status','Открываю сохранённую сессию Chromium для ручной проверки…');try{const d=await api('api/retry-ozon',{});$('challenge-panel').hidden=false;show('challenge-info',d.last_challenge||{url:d.url,title:d.title,challenge:d.challenge});show('status',d.challenge?'Окно проверки Ozon открыто. Пройдите проверку в окне ниже, затем нажмите «Проверить результат».':'Страница Ozon открыта в Chromium Bridge. Проверьте её и нажмите «Проверить результат».');await refreshChallenge();if(challengeTimer)clearInterval(challengeTimer);challengeTimer=setInterval(refreshChallenge,1800);}catch(e){show('status',e.message);if(e.payload&&e.payload.diagnostics){$('challenge-panel').hidden=false;show('challenge-info',e.payload.diagnostics);await refreshChallenge();if(challengeTimer)clearInterval(challengeTimer);challengeTimer=setInterval(refreshChallenge,1800);}}finally{b.disabled=false}};
$('challenge-screen').onclick=async e=>{const r=e.currentTarget.getBoundingClientRect();const x=(e.clientX-r.left)/r.width*1366;const y=(e.clientY-r.top)/r.height*900;try{await api('api/challenge/click',{x,y});await refreshChallenge()}catch(x){show('challenge-info',x.message)}};
$('challenge-send').onclick=async()=>{try{await api('api/challenge/type',{text:$('challenge-text').value});$('challenge-text').value='';await refreshChallenge()}catch(e){show('challenge-info',e.message)}};
$('challenge-verify').onclick=async()=>{try{const d=await api('api/challenge/verify',{});if(challengeTimer)clearInterval(challengeTimer);$('challenge-panel').hidden=true;$('antibot-notice').hidden=true;$('retry-ozon').hidden=true;show('status','Сессия подтверждена. Аккаунт: '+d.user_id);await status()}catch(e){show('challenge-info',e.message);await refreshChallenge()}};
$('login').onsubmit=async e=>{e.preventDefault();const form=e.currentTarget;const button=form.querySelector('button');button.disabled=true;show('status','Отправляю один запрос в Ozon…');try{const d=await api('api/login/start',{login:form.login.value});$('otp').hidden=false;$('retry').hidden=false;show('status',d.already_pending?'Код уже запрашивался. Повторно SMS не отправляли — введите ранее полученный код.':'Ozon перешёл к подтверждению ('+d.channel+'). Введите полученный SMS-код.');}catch(x){$('otp').hidden=true;show('status',x.message);}finally{button.disabled=false}};
$('retry').onclick=async()=>{const button=$('retry');button.disabled=true;show('status','Проверяю, можно ли запросить новый код…');try{const d=await api('api/login/start',{login:$('login').elements.login.value,retry:true});$('otp').hidden=false;$('retry').hidden=false;show('status',d.already_pending?'Предыдущий запрос ещё активен.':'Повторный запрос кода отправлен Ozon.');}catch(x){show('status',x.message)}finally{button.disabled=false}};
async function submitCode(formId,kind){const form=$(formId);const button=form.querySelector('button');const code=form.querySelector('input[name="code"]').value.trim();button.disabled=true;show('status',kind==='email'?'Проверяю код из письма…':'Проверяю SMS-код…');try{const d=await api('api/login/code',{code});if(d.signed_in){show('status','Вход выполнен. Аккаунт: '+(d.user_id||'подтверждён'));$('otp').hidden=true;$('email-otp').hidden=true;$('retry').hidden=true;$('login').hidden=true;$('antibot-notice').hidden=true;$('retry-ozon').hidden=true;$('challenge-panel').hidden=true;if(challengeTimer)clearInterval(challengeTimer);}else{show('status','Ozon пока не подтвердил вход: '+(d.detail||'проверьте код'));}}catch(x){if(x.payload&&x.payload.next_step_required){$('otp').hidden=true;$('email-otp').hidden=false;$('email-otp').querySelector('input[name="code"]').value='';show('status','SMS-код отправлен. Ozon запросил второй код — проверьте почту и введите его в отдельное поле. '+(x.payload.detail||x.message));}else{show('status',x.message)}}finally{button.disabled=false}}$('otp').onsubmit=async e=>{e.preventDefault();await submitCode('otp','sms')};$('email-otp').onsubmit=async e=>{e.preventDefault();await submitCode('email-otp','email')};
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


def _token_stem(token: str) -> str:
    """Remove common Russian inflection endings for product-name matching."""
    endings = (
        "иями", "ями", "ами", "ого", "ему", "ому", "ее", "ие",
        "ый", "ий", "ой", "ая", "яя", "ое", "ее", "ых", "их",
        "ыми", "ими", "ую", "юю", "ам", "ям", "ом", "ем",
        "ах", "ях", "ов", "ев", "ей", "ью", "ия", "ья",
        "ка", "ки", "ку", "ке", "ок", "ек", "а", "я", "ы",
        "и", "е", "о", "у", "ю", "ь",
    )
    for ending in endings:
        if len(token) - len(ending) >= 4 and token.endswith(ending):
            return token[:-len(ending)]
    return token


def _phrase_tokens(value: str) -> set[str]:
    """Return directly matched product tokens with Russian inflection normalization only."""
    return {_token_stem(token) for token in _content_tokens(value)}


def _is_primary_grocery_match(query: str, title: str | None) -> bool:
    """Reject single-word matches where the requested grocery is only a late ingredient.

    For example, "картошка" must not match baby fish-and-vegetable puree
    merely because "картофель" appears at the end of its title. A product
    title may contain a leading brand/type, so allow the matching word among
    the first four title tokens.
    """
    query_tokens = _phrase_tokens(query)
    if len(query_tokens) != 1:
        return True
    equivalents = set(query_tokens)
    title_tokens = [
        _token_stem(token)
        for token in _normalise(title or "").split()
        if len(token) >= 3 and token not in _MATCH_STOP_WORDS
    ]
    try:
        position = next(i for i, token in enumerate(title_tokens) if token in equivalents)
    except StopIteration:
        return False
    return position < 4


def _similarity(query: str, title: str | None) -> float:
    """Score product-name relevance using direct normalized token matches only."""
    query_tokens = _phrase_tokens(query)
    title_tokens = _phrase_tokens(title or "")
    if not query_tokens or not title_tokens:
        return 0.0
    direct_hits = len(query_tokens.intersection(title_tokens))
    return direct_hits / len(query_tokens)


async def _status_payload():
    result = await _run_ozon(session.session_status)
    return _dump(result)


async def _favorites_payload():
    items = await _get_favorites_cached()
    return {"items": items, "count": len(items), "cached": True}


async def _search_payload(query: str):
    items = await _run_ozon(lambda: catalog.search(query=query, sort="rating", limit=12))
    return {"items": _dump(items), "count": len(items)}


async def home(request: Request):
    return HTMLResponse(PAGE)


async def status_route(request: Request):
    if _login_pending():
        return JSONResponse({"signed_in": False, "state": "login_pending", "detail": "Ожидается код входа."})
    if _OZON_STATE.get("login_required") and not _ANTIBOT_BLOCKED:
        return JSONResponse({"signed_in": False, "state": "auth_expired", "detail": "Войдите в Ozon через Bridge."})
    if _ANTIBOT_BLOCKED:
        return JSONResponse({
            "signed_in": False,
            "antibot_blocked": True,
            "state": _OZON_STATE.get("state"),
            "diagnostics": _OZON_STATE.get("diagnostics", {}),
            "detail": "Automatic Ozon requests are paused; inspect the same-profile Chromium window.",
        })
    try:
        return JSONResponse(await _status_payload())
    except Exception as err:
        _LOGGER.warning("Ozon session status failed: %s", err)
        if _ANTIBOT_BLOCKED:
            return JSONResponse({
                "signed_in": False,
                "antibot_blocked": True,
                "detail": "Ozon antibot challenge is active; automatic requests are paused.",
            })
        return JSONResponse({"signed_in": False, "detail": str(err)}, status_code=503)


async def challenge_open_route(request: Request):
    """Open Ozon once in the add-on's own persistent Chromium after an explicit user click."""
    global _LAST_OZON_REQUEST_AT, _ANTIBOT_BLOCKED, _MANUAL_REVIEW
    _ANTIBOT_BLOCKED = True
    _MANUAL_REVIEW = True
    try:
        _save_antibot_guard()
        def open_browser():
            browser_session = get_session()
            try:
                browser_session._ensure_browser()
            except RuntimeError as err:
                if "antibot challenge not passed" not in str(err).casefold():
                    raise
            page = getattr(browser_session, "_page", None)
            if page is None:
                raise RuntimeError("Chromium не создал страницу Ozon")
            title = page.title() or ""
            return {
                "url": page.url,
                "title": title[:240],
                "challenge": bool(re.search(r"antibot|captcha|доступ ограничен|проверяем ваш браузер", title, re.I)),
                "last_challenge": getattr(browser_session, "_last_challenge", {}),
            }

        async with _OZON_LOCK:
            wait_seconds = _OZON_MIN_INTERVAL_SECONDS - (time.monotonic() - _LAST_OZON_REQUEST_AT)
            if wait_seconds > 0:
                await asyncio.sleep(wait_seconds)
            _LAST_OZON_REQUEST_AT = time.monotonic()
            result = await run_blocking(open_browser)
        _OZON_STATE.update({
            "state": "antibot" if result["challenge"] else "manual_review",
            "checked_at": time.time(),
            "diagnostics": result.get("last_challenge") or {"url": result["url"], "title": result["title"]},
        })
        _save_ozon_state()
        return JSONResponse({"ok": True, **result})
    except Exception as err:
        _LOGGER.warning("Manual Chromium open failed: %s", err)
        return JSONResponse({"error": str(err)[:300], "diagnostics": _OZON_STATE.get("diagnostics", {})}, status_code=503)


async def challenge_screen_route(request: Request):
    """Show the actual persistent Chromium window for user-operated review."""
    try:
        def screenshot():
            page = getattr(get_session(), "_page", None)
            return page.screenshot(type="jpeg", quality=65) if page is not None else None
        data = await run_blocking(screenshot)
        if data is None:
            return JSONResponse({"error": "Окно проверки Ozon ещё не открыто"}, status_code=404)
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})
    except Exception as err:
        return JSONResponse({"error": str(err)[:240]}, status_code=503)

async def challenge_click_route(request: Request):
    """Forward a user click to the same Chromium page; no automatic solving."""
    try:
        body = await request.json()
        x, y = float(body.get("x", -1)), float(body.get("y", -1))
        if not (0 <= x <= 1366 and 0 <= y <= 900):
            return JSONResponse({"error": "Координаты вне окна Chromium"}, status_code=400)
        def click():
            page = getattr(get_session(), "_page", None)
            if page is None:
                raise RuntimeError("Окно проверки Ozon не открыто")
            page.mouse.click(x, y)
        await run_blocking(click)
        return JSONResponse({"ok": True})
    except Exception as err:
        return JSONResponse({"error": str(err)[:240]}, status_code=503)

async def challenge_type_route(request: Request):
    """Type only text explicitly supplied by the user."""
    try:
        body = await request.json()
        value = str(body.get("text", ""))
        if len(value) > 120:
            return JSONResponse({"error": "Слишком длинный ввод"}, status_code=400)
        def type_text():
            page = getattr(get_session(), "_page", None)
            if page is None:
                raise RuntimeError("Окно проверки Ozon не открыто")
            page.keyboard.insert_text(value)
        await run_blocking(type_text)
        return JSONResponse({"ok": True})
    except Exception as err:
        return JSONResponse({"error": str(err)[:240]}, status_code=503)

async def challenge_verify_route(request: Request):
    """Verify challenge and authenticated cookie after the user's manual action."""
    try:
        def verify():
            browser_session = get_session()
            page = getattr(browser_session, "_page", None)
            if page is None:
                raise RuntimeError("Страница Chromium отсутствует")
            page.wait_for_timeout(1200)
            title = page.title() or ""
            url = page.url
            body = " ".join((page.locator("body").inner_text(timeout=1200) or "").split())[:240]
            blocked = bool(re.search(r"antibot|captcha|доступ ограничен|проверяем ваш браузер", title + " " + body, re.I))
            user = browser_session.signed_in_user()
            return {"blocked": blocked, "signed_in": bool(user), "user_id": user, "url": url, "title": title[:240], "body_excerpt": body}
        result = await run_blocking(verify)
        _OZON_STATE.update({"state": "antibot" if result["blocked"] else ("authenticated" if result["signed_in"] else "auth_expired"), "checked_at": time.time(), "diagnostics": result})
        _save_ozon_state()
        if result["blocked"]:
            return JSONResponse({"error": "Проверка Ozon ещё отображается", "diagnostics": result}, status_code=409)
        if not result["signed_in"]:
            return JSONResponse({"error": "Страница открылась, но авторизация не подтверждена", "diagnostics": result}, status_code=409)
        # Keep the pause in place until the manual check is confirmed.
        refreshed = await _run_ozon(lambda: get_session().refresh(), allow_when_blocked=True)
        if not refreshed:
            _OZON_STATE.update({"state": "auth_expired", "checked_at": time.time(), "diagnostics": result})
            _save_ozon_state()
            return JSONResponse({"error": "Проверка пройдена, но Ozon не подтвердил действующую сессию", "diagnostics": result}, status_code=409)
        _confirm_session()
        return JSONResponse({"ok": True, "signed_in": True, "user_id": result["user_id"], "diagnostics": result})
    except Exception as err:
        return JSONResponse({"error": str(err)[:300]}, status_code=503)

async def retry_ozon_route(request: Request):
    """After an explicit click, open the saved Chromium session for manual review."""
    response = await challenge_open_route(request)
    try:
        payload = json.loads(response.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        payload = {"error": "Не удалось прочитать результат открытия Chromium"}
    if response.status_code >= 400:
        return JSONResponse({
            **payload,
            "antibot_blocked": True,
            "diagnostics": payload.get("diagnostics") or _OZON_STATE.get("diagnostics", {}),
        }, status_code=response.status_code)
    # Keep automation paused until the user explicitly verifies the same-profile page.
    return JSONResponse({**payload, "antibot_blocked": True, "challenge_opened": True})


async def delete_profile_route(request: Request):
    """Delete only the persisted Chromium authorization profile after explicit confirmation."""
    global _LOGIN_PENDING, _LOGIN_PENDING_AT, _LOGIN_LAST_ATTEMPT, _LOGIN_LAST_ATTEMPT_AT
    try:
        async with _LOGIN_LOCK:
            async with _OZON_LOCK:
                profile = (_DATA / "profile").resolve()
                if profile != Path("/data/profile"):
                    raise RuntimeError("Отказано: путь профиля не совпадает с /data/profile")
                # Close the persistent Chromium context on its owning worker
                # before deleting files; otherwise Chromium can flush the old
                # session back to disk and resurrect the profile on next login.
                session_instance = await run_blocking(get_session)
                await run_blocking(session_instance.close)
                get_session.cache_clear()
                if profile.is_dir():
                    shutil.rmtree(profile)
                for stale_session_file in (Path("/data/profile.backup"), Path("/data/state.json")):
                    if stale_session_file.is_dir():
                        shutil.rmtree(stale_session_file)
                    else:
                        stale_session_file.unlink(missing_ok=True)
                _LOGIN_PENDING = None
                _LOGIN_PENDING_AT = 0.0
                _LOGIN_LAST_ATTEMPT = None
                _LOGIN_LAST_ATTEMPT_AT = 0.0
                _LOGIN_GUARD_FILE.unlink(missing_ok=True)
                _reset_favorites_cache()
                _OZON_STATE.update(state="auth_expired", login_required=True, checked_at=time.time(), diagnostics={})
                _save_ozon_state()
                _DATA.mkdir(parents=True, exist_ok=True)
            return JSONResponse({
                "ok": True,
                "detail": "Профиль авторизации и cookies удалены. API-токен и список покупок не затронуты. Для работы с Ozon войдите заново.",
            })
    except Exception as err:
        _LOGGER.exception("Could not delete Ozon authorization profile")
        return JSONResponse({"error": f"Не удалось удалить профиль авторизации: {err}"}, status_code=500)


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
            # Explicit phone submission is a user-requested login action, not background automation.
            # Permit this one request even if the automatic-traffic circuit breaker is open.
            step = await _run_ozon(lambda: session.start_login(login), allow_when_blocked=True)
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
    except AntibotPausedError as err:
        _LOGGER.info("Ozon login start skipped locally; no Ozon request sent: %s", err)
        return JSONResponse({"error": str(err), "request_sent_to_ozon": False}, status_code=423)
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
                result = await _run_ozon(lambda: session.submit_login_code(code), allow_when_blocked=True)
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
            if _signed_in(result) is True:
                _reset_favorites_cache()
                _confirm_session()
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



async def favorites_route(request: Request):
    try:
        return JSONResponse(await _favorites_payload())
    except AntibotPausedError as err:
        _LOGGER.info("Ozon favorites read skipped locally; no Ozon request sent: %s", err)
        return JSONResponse({"error": str(err), "request_sent_to_ozon": False}, status_code=423)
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
        product = await _run_ozon(lambda: catalog.product_details(sku))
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
            result = await _run_ozon(lambda s=sku, q=quantity: cart.set_cart_quantity(s, q))
            results.append({"sku": sku, **_dump(result)})
        return JSONResponse({"items": results, "count": len(results), "order_placed": False})
    except Exception as err:
        _LOGGER.warning("Ozon cart update failed: %s", err)
        return JSONResponse({"error": str(err)}, status_code=503)


async def remove_cart_route(request: Request):
    """Remove exact SKUs from the cart when their shopping-list items are checked off."""
    try:
        body = await request.json()
        skus = body.get("skus", [])
        if not isinstance(skus, list) or not 1 <= len(skus) <= 100:
            return JSONResponse({"error": "skus должен содержать от 1 до 100 SKU"}, status_code=400)
        clean_skus = [str(sku).strip() for sku in skus]
        if any(not sku.isdigit() for sku in clean_skus):
            return JSONResponse({"error": "Каждый SKU должен содержать только цифры"}, status_code=400)
        results = []
        for sku in sorted(set(clean_skus)):
            result = await _run_ozon(lambda s=sku: cart.set_cart_quantity(s, 0))
            results.append({"sku": sku, **_dump(result)})
        return JSONResponse({"items": results, "count": len(results), "order_placed": False})
    except Exception as err:
        _LOGGER.warning("Ozon cart item removal failed: %s", err)
        return JSONResponse({"error": str(err)}, status_code=503)


async def cart_route(request: Request):
    """Read back the Ozon cart; this never changes selection or places an order."""
    try:
        result = await _run_ozon(cart.get_cart)
        return JSONResponse(_dump(result))
    except Exception as err:
        _LOGGER.warning("Ozon cart read failed: %s", err)
        return JSONResponse({"error": str(err)}, status_code=503)


async def bought_items_route(request: Request):
    """Read-only check which SKUs were actually received in completed orders."""
    try:
        body = await request.json()
        skus = body.get("skus", [])
        if not isinstance(skus, list) or not 1 <= len(skus) <= 100:
            return JSONResponse({"error": "skus должен содержать от 1 до 100 SKU"}, status_code=400)
        clean_skus = [str(sku).strip() for sku in skus]
        if any(not sku.isdigit() for sku in clean_skus):
            return JSONResponse({"error": "Каждый SKU должен содержать только цифры"}, status_code=400)
        result = await _run_ozon(lambda: catalog.bought_items(skus=clean_skus, scan_orders=1))
        return JSONResponse(_dump(result))
    except Exception as err:
        _LOGGER.warning("Ozon received-items check failed: %s", err)
        return JSONResponse({"error": str(err)}, status_code=503)


async def _search_fresh_category(query: str):
    """Search only Fresh; keep a randomized 15–21 second gap between searches."""
    global _LAST_FRESH_SEARCH_AT
    async with _FRESH_SEARCH_LOCK:
        interval = random.uniform(_FRESH_SEARCH_MIN_INTERVAL_SECONDS, _FRESH_SEARCH_MAX_INTERVAL_SECONDS)
        wait_seconds = interval - (time.monotonic() - _LAST_FRESH_SEARCH_AT)
        if wait_seconds > 0:
            await asyncio.sleep(wait_seconds)
        try:
            # Search the first 20 Fresh cards in Ozon's default order.
            # Rating is read from each relevant product card below, not requested
            # as a search sort parameter (search tiles do not contain ratings).
            search_url = (
                "/category/supermarket-25000/?miniapp=supermarket"
                f"&text={quote(query, safe='')}"
            )
            result = await _run_ozon(
                lambda: catalog._paginate_tiles(search_url, 20)
            )
        except AntibotPausedError:
            raise
        except Exception:
            _LAST_FRESH_SEARCH_AT = time.monotonic()
            raise
        _LAST_FRESH_SEARCH_AT = time.monotonic()
        return result


async def match_route(request: Request):
    try:
        body = await request.json()
        names = body.get("items", [])
        if not isinstance(names, list) or len(names) > 100:
            return JSONResponse({"error": "items должен быть списком до 100 позиций"}, status_code=400)
        clean_names = [str(name).strip()[:160] for name in names if str(name).strip()]
        if not clean_names:
            return JSONResponse({"matches": [], "count": 0})
        try:
            # Favorites are served from a persistent local snapshot and refreshed at most every 30 minutes.
            favorite_items = await _get_favorites_cached()
        except Exception as err:
            if _ANTIBOT_BLOCKED or _OZON_STATE.get("login_required") or _login_pending():
                raise
            _LOGGER.warning("Ozon favorites read failed during Fresh matching (%s)", type(err).__name__)
            favorite_items = []

        first_only = body.get("first_only") is True
        favorites_by_sku = {
            str(item.get("sku", "")).strip(): item
            for item in favorite_items if isinstance(item, dict)
        }
        output = []
        for name in clean_names:
            # One Fresh search per item, limited to its first 20 cards.
            found_by_sku = {}
            found = await _search_fresh_category(name)
            for item in found:
                sku = str(getattr(item, "sku", "")).strip()
                if sku.isdigit():
                    found_by_sku[sku] = item

            relevant = [
                (_similarity(name, item.title), item)
                for item in found_by_sku.values()
                if getattr(item, "title", None)
                and _is_primary_grocery_match(name, item.title)
            ]
            relevant = [(score, item) for score, item in relevant if score >= 0.6]

            # Only exact Fresh SKUs with a relevant current title can win.
            # When the caller only needs one result, check favorites first.
            favorite_scores = {}
            for _, item in relevant:
                sku = str(item.sku).strip()
                favorite = favorites_by_sku.get(sku)
                if favorite:
                    title = favorite.get("title")
                    score = _similarity(name, title)
                    if score >= 0.6 and _is_primary_grocery_match(name, title):
                        favorite_scores[sku] = score
            relevant.sort(key=lambda pair: favorite_scores.get(str(pair[1].sku).strip(), 0), reverse=True)

            rated = []
            pack_info = {}
            favorite_sku = None
            for score, item in relevant:
                sku = str(item.sku).strip()
                rating = None
                try:
                    card = await _run_ozon(lambda sku=sku: catalog.product_details(sku))
                    if getattr(card, "available", None) is False:
                        continue
                    if first_only and card is not None:
                        pack_info[sku] = {
                            "sku": sku,
                            "title": getattr(card, "title", None),
                            "characteristics": _dump(getattr(card, "characteristics", [])),
                        }
                    rating = getattr(card, "rating", None)
                except AntibotPausedError:
                    raise
                except Exception as err:
                    if _ANTIBOT_BLOCKED or _OZON_STATE.get("login_required") or _login_pending():
                        raise
                    _LOGGER.warning("Could not read Fresh rating for SKU %s (%s)", sku, type(err).__name__)
                if sku in favorite_scores and favorite_sku is None:
                    favorite_sku = sku
                    if first_only:
                        break
                    continue
                rated.append((rating, score, item))
            rated.sort(
                key=lambda row: (row[0] is not None, row[0] if row[0] is not None else -1, row[1]),
                reverse=True,
            )
            candidates = [found_by_sku[favorite_sku]] if favorite_sku else []
            candidates.extend(item for _, _, item in rated)
            candidates = candidates[:1 if first_only else 20]
            source = "ozon_fresh_favorites" if favorite_sku else "ozon_fresh_category"
            output.append({
                "query": name,
                "source": source,
                "favorite_match": bool(favorite_sku),
                "search_variants": [name],
                "candidates": [_dump(item) for item in candidates],
            })
            if first_only and candidates:
                output[-1]["selected_pack"] = pack_info.get(str(candidates[0].sku).strip())
        return JSONResponse({"matches": output, "count": len(output)})
    except AntibotPausedError as err:
        _LOGGER.info("Ozon item matching skipped locally; no Ozon request sent: %s", err)
        return JSONResponse({"error": str(err), "request_sent_to_ozon": False}, status_code=423)
    except Exception as err:
        _LOGGER.warning("Ozon item matching failed (%s)", type(err).__name__)
        return JSONResponse({"error": str(err)}, status_code=503)


async def recovery_status_route(request: Request):
    """Expose the local circuit-breaker state without contacting Ozon."""
    state = _OZON_STATE.get("state", "unknown")
    if _login_pending():
        state = "login_pending"
    elif _OZON_STATE.get("login_required"):
        state = "auth_expired"
    return JSONResponse({
        "antibot_blocked": _ANTIBOT_BLOCKED,
        "state": state,
        "checked_at": _OZON_STATE.get("checked_at", 0),
    })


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
    Route("/api/retry-ozon", retry_ozon_route, methods=["POST"]),
    Route("/api/challenge/open", challenge_open_route, methods=["POST"]),
    Route("/api/challenge/screen", challenge_screen_route, methods=["GET"]),
    Route("/api/challenge/click", challenge_click_route, methods=["POST"]),
    Route("/api/challenge/type", challenge_type_route, methods=["POST"]),
    Route("/api/challenge/verify", challenge_verify_route, methods=["POST"]),
    Route("/api/delete-profile", delete_profile_route, methods=["POST"]),
    Route("/api/login/start", login_start, methods=["POST"]),
    Route("/api/login/code", login_code, methods=["POST"]),
    Route("/api/favorites", favorites_route, methods=["GET"]),
    Route("/api/search", search_route, methods=["POST"]),
    Route("/health", health, methods=["GET"]),
])

internal_app = Starlette(routes=[
    Route("/api/status", status_route, methods=["GET"]),
    Route("/api/recovery-status", recovery_status_route, methods=["GET"]),
    Route("/api/favorites", favorites_route, methods=["GET"]),
    Route("/api/search", search_route, methods=["POST"]),
    Route("/api/match", match_route, methods=["POST"]),
    Route("/api/product/{sku:str}", product_route, methods=["GET"]),
    Route("/api/cart", cart_route, methods=["GET"]),
    Route("/api/orders/bought-items", bought_items_route, methods=["POST"]),
    Route("/api/cart/add", add_cart_route, methods=["POST"]),
    Route("/api/cart/remove", remove_cart_route, methods=["POST"]),
    Route("/health", health, methods=["GET"]),
])


_ANTIBOT_RECOVERY_INTERVAL_SECONDS = 15 * 60


async def _automatic_antibot_recovery():
    """Probe the existing browser session occasionally; never solve or bypass a challenge."""
    while True:
        await asyncio.sleep(_ANTIBOT_RECOVERY_INTERVAL_SECONDS)
        if not _ANTIBOT_BLOCKED or _MANUAL_REVIEW or _login_pending() or _OZON_STATE.get("login_required"):
            continue
        try:
            result = await _run_ozon(
                session.session_status,
                allow_when_blocked=True,
            )
            if _MANUAL_REVIEW or _login_pending():
                continue
            if _signed_in(result) is True:
                _confirm_session()
                _LOGGER.warning(
                    "Ozon session recovered automatically; Bridge antibot lock cleared"
                )
            else:
                _OZON_STATE.update({
                    "state": "antibot",
                    "checked_at": time.time(),
                })
                _save_ozon_state()
                _LOGGER.info(
                    "Automatic Ozon recovery probe: session is not authenticated yet; sync remains paused"
                )
        except Exception as err:
            _LOGGER.info(
                "Automatic Ozon recovery probe did not confirm recovery; sync remains paused (%s)",
                type(err).__name__,
            )


async def _serve():
    ingress_config = uvicorn.Config(IngressOnly(ingress_app), host="0.0.0.0", port=_INGRESS_PORT, log_level="info")
    internal_config = uvicorn.Config(TokenRequired(internal_app), host="0.0.0.0", port=_INTERNAL_PORT, log_level="warning")
    await asyncio.gather(
        _automatic_antibot_recovery(),
        uvicorn.Server(ingress_config).serve(),
        uvicorn.Server(internal_config).serve(),
    )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_serve())
