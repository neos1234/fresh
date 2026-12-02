"""Ingress-only web interface for the Ozon buyer session."""

import hmac
import json
import logging
import os
from html import escape
from pathlib import Path

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from starlette.routing import Route
import uvicorn

from ozon_mcp.dependencies import run_blocking
from ozon_mcp.services import catalog, favorites, session

_LOGGER = logging.getLogger("ozon_fresh_bridge")
_API_TOKEN = os.environ.get("OZON_BRIDGE_API_TOKEN", "")
_PORT = int(os.environ.get("PORT", "8099"))

PAGE = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Ozon Fresh</title><style>
body{font:16px system-ui;max-width:760px;margin:32px auto;padding:0 16px;color:#202124}
section{border:1px solid #ddd;border-radius:12px;padding:18px;margin:16px 0}
input,button{font:inherit;padding:10px;border:1px solid #aaa;border-radius:8px;margin:4px 0;max-width:100%}
input{width:min(420px,95%)}button{cursor:pointer;background:#f3f5f7}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f6f6f6;padding:12px;border-radius:8px}
small{color:#555}.danger{color:#9b1c1c}
</style></head><body>
<h1>Ozon Fresh</h1>
<p>Локальная авторизация покупательского аккаунта Ozon. SMS-код вводится только здесь, внутри Home Assistant.</p>
<section><h2>1. Авторизация</h2>
<form id="login"><label>Телефон Ozon<br><input name="login" type="tel" autocomplete="tel" placeholder="+7..." required></label><br><button>Запросить код</button></form>
<form id="otp" hidden><label>Одноразовый код из SMS<br><input name="code" inputmode="numeric" autocomplete="one-time-code" required></label><br><button>Подтвердить вход</button></form>
<p id="status">Проверка сессии…</p></section>
<section><h2>2. Избранное</h2><button id="fav">Загрузить избранное</button><pre id="favorites">Пока не загружено</pre></section>
<section><h2>3. Поиск товара</h2><form id="search"><input name="q" placeholder="Например, молоко 3.2%" required><button>Найти</button></form><pre id="results">Введите запрос</pre></section>
<p class="danger"><b>Безопасность:</b> профиль браузера даёт доступ к аккаунту. Не публикуйте его и не делитесь доступом к Home Assistant. Изменение корзины и оформление заказов отключены.</p>
<script>
const $=id=>document.getElementById(id);
async function api(path,body){const r=await fetch(path,{method:body?'POST':'GET',headers:body?{'Content-Type':'application/json'}:{},body:body?JSON.stringify(body):undefined,credentials:'same-origin'});const d=await r.json();if(!r.ok)throw Error(d.error||'Ошибка запроса');return d}
function show(id,x){$(id).textContent=typeof x==='string'?x:JSON.stringify(x,null,2)}
async function status(){try{const d=await api('api/status');show('status',d.signed_in?'Вход выполнен. Аккаунт: '+(d.user_id||'подтверждён'):'Не авторизован. '+(d.detail||''));}catch(e){show('status',e.message)}}
$('login').onsubmit=async e=>{e.preventDefault();try{const d=await api('api/login/start',{login:e.target.login.value});$('otp').hidden=false;show('status','Ozon запросил одноразовый код ('+d.channel+'). Проверьте SMS.');}catch(x){show('status',x.message)}};
$('otp').onsubmit=async e=>{e.preventDefault();try{const d=await api('api/login/code',{code:e.target.code.value});$('otp').hidden=true;show('status',d.signed_in?'Вход выполнен.':'Код не принят: '+(d.detail||''));await status()}catch(x){show('status',x.message)}};
$('fav').onclick=async()=>{try{show('favorites',await api('api/favorites'))}catch(e){show('favorites',e.message)}};
$('search').onsubmit=async e=>{e.preventDefault();try{show('results',await api('api/search',{query:e.target.q.value}))}catch(x){show('results',x.message)}};
status();
</script></body></html>"""


def _dump(value):
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, list):
        return [_dump(item) for item in value]
    return value


def _authorized(request: Request) -> bool:
    if not _API_TOKEN:
        return True
    supplied = request.headers.get("x-api-key", "")
    return hmac.compare_digest(supplied, _API_TOKEN)


def _same_origin(request: Request) -> bool:
    origin = request.headers.get("origin")
    if not origin:
        return True
    return origin == f"{request.url.scheme}://{request.headers.get('host', '')}"


async def home(request: Request):
    return HTMLResponse(PAGE)


async def status(request: Request):
    try:
        result = await run_blocking(session.session_status)
        return JSONResponse(_dump(result))
    except Exception as err:
        _LOGGER.warning("Ozon session status failed: %s", err)
        return JSONResponse({"signed_in": False, "detail": str(err)}, status_code=503)


async def login_start(request: Request):
    if not _same_origin(request):
        return JSONResponse({"error": "Недопустимый источник запроса"}, status_code=403)
    try:
        body = await request.json()
        login = str(body.get("login", "")).strip()
        if not login or len(login) > 80:
            return JSONResponse({"error": "Укажите номер телефона Ozon"}, status_code=400)
        channel = await run_blocking(lambda: session.start_login(login))
        return JSONResponse({"ok": True, "channel": channel})
    except Exception as err:
        _LOGGER.warning("Ozon login start failed: %s", err)
        return JSONResponse({"error": str(err)}, status_code=400)


async def login_code(request: Request):
    if not _same_origin(request):
        return JSONResponse({"error": "Недопустимый источник запроса"}, status_code=403)
    try:
        body = await request.json()
        code = str(body.get("code", "")).strip()
        if not code.isdigit() or not 4 <= len(code) <= 8:
            return JSONResponse({"error": "Проверьте одноразовый код"}, status_code=400)
        result = await run_blocking(lambda: session.submit_login_code(code))
        return JSONResponse(_dump(result), status_code=200 if result.signed_in else 400)
    except Exception as err:
        _LOGGER.warning("Ozon login completion failed: %s", err)
        return JSONResponse({"error": str(err)}, status_code=400)


async def read_favorites(request: Request):
    if not _authorized(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    try:
        items = await run_blocking(lambda: favorites.list_favorites(limit=100))
        return JSONResponse({"items": _dump(items), "count": len(items)})
    except Exception as err:
        _LOGGER.warning("Ozon favorites read failed: %s", err)
        return JSONResponse({"error": str(err)}, status_code=503)


async def search_products(request: Request):
    if not _authorized(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    try:
        body = await request.json()
        query = str(body.get("query", "")).strip()
        if not query or len(query) > 160:
            return JSONResponse({"error": "Введите запрос длиной до 160 символов"}, status_code=400)
        items = await run_blocking(lambda: catalog.search(query=query, sort="rating", limit=24))
        return JSONResponse({"items": _dump(items), "count": len(items)})
    except Exception as err:
        _LOGGER.warning("Ozon catalog search failed: %s", err)
        return JSONResponse({"error": str(err)}, status_code=503)


async def health(request: Request):
    return PlainTextResponse("ok")


app = Starlette(routes=[
    Route("/", home, methods=["GET"]),
    Route("/api/status", status, methods=["GET"]),
    Route("/api/login/start", login_start, methods=["POST"]),
    Route("/api/login/code", login_code, methods=["POST"]),
    Route("/api/favorites", read_favorites, methods=["GET"]),
    Route("/api/search", search_products, methods=["POST"]),
    Route("/health", health, methods=["GET"]),
])


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    uvicorn.run(app, host="0.0.0.0", port=_PORT, log_level="info")
