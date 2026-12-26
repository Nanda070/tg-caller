"""Local control API (127.0.0.1 only, bearer token). Port + token go to run/serve.json."""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import secrets

from aiohttp import web

from .config import CHANNEL_SERVE_FILE, RUN_DIR, SERVE_FILE
from .service import ApiError, Service


def make_app(svc: Service, token: str) -> web.Application:
    @web.middleware
    async def guard(request: web.Request, handler):
        got = request.headers.get("Authorization", "")
        if not hmac.compare_digest(got, f"Bearer {token}"):
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        try:
            return await handler(request)
        except ApiError as e:
            return web.json_response({"ok": False, "error": e.message}, status=e.status)
        except (ValueError, KeyError, TypeError) as e:
            return web.json_response({"ok": False, "error": f"bad request: {e}"}, status=400)

    async def body(request) -> dict:
        try:
            d = await request.json()
        except Exception:  # noqa: BLE001
            raise ValueError("JSON body required")
        if not isinstance(d, dict):
            raise ValueError("JSON object required")
        return d

    def text_of(d: dict, limit: int = 2000) -> str:
        t = d.get("text")
        if not isinstance(t, str) or not t.strip():
            raise ValueError("'text' (non-empty string) required")
        return t[:limit]

    async def h_status(request):
        return web.json_response(svc.status())

    async def h_call(request):
        d = await body(request)
        r = await svc.start_call(
            text_of(d), repeat=int(d.get("repeat", 1)), voice=d.get("voice"), timeout=int(d.get("timeout", 30)),
            listen=bool(d.get("listen", False)), wait=bool(d.get("wait", False)),
            caller=str(d.get("caller") or "")[:80])
        return web.json_response(r)

    async def h_say(request):
        return web.json_response(await svc.say(text_of(await body(request))))

    async def h_hangup(request):
        return web.json_response(await svc.hangup("api"))

    async def h_busy(request):
        d = await body(request)
        if "on" not in d or not isinstance(d["on"], bool):
            raise ValueError("'on' (bool) required")
        return web.json_response(svc.set_busy(d["on"], d.get("notify")))

    async def h_warm(request):
        d = await body(request)
        return web.json_response(svc.set_warm(bool(d.get("on", True))))

    async def h_shutdown(request):
        svc.stop_event.set()
        return web.json_response({"ok": True})

    async def h_message(request):
        d = await body(request)
        return web.json_response(await svc.send_message(text_of(d, 40_000), str(d.get("to") or "")))

    async def h_group_join(request):
        d = await body(request)
        chat = d.get("chat")
        if isinstance(chat, bool) or not isinstance(chat, (int, str)) or not str(chat).strip():
            raise ValueError("'chat' (chat id or @username) required")
        return web.json_response(await svc.join_group_api(chat if isinstance(chat, int) else chat.strip()[:100]))

    async def h_group_leave(request):
        return web.json_response(await svc.leave_group())

    async def h_events(request):
        since = request.headers.get("Last-Event-ID") or request.query.get("since")
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
        await resp.prepare(request)
        q = svc.hub.subscribe(int(since) if since and since.isdigit() else None)
        try:
            await resp.write(b": connected\n\n")
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=15)
                    await resp.write(f"id: {ev['id']}\nevent: {ev['type']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n".encode())
                except asyncio.TimeoutError:
                    await resp.write(b": ping\n\n")
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            svc.hub.unsubscribe(q)
        return resp

    app = web.Application(middlewares=[guard])
    app.add_routes([
        web.get("/status", h_status), web.post("/call", h_call), web.post("/say", h_say),
        web.post("/hangup", h_hangup), web.post("/busy", h_busy), web.post("/message", h_message),
        web.get("/events", h_events), web.post("/warm", h_warm), web.post("/shutdown", h_shutdown),
        web.post("/group/join", h_group_join), web.post("/group/leave", h_group_leave),
    ])
    return app


async def start_api(svc: Service, port: int = 0, token: str | None = None, write_file: bool = True):
    """Bind 127.0.0.1 only. Returns (runner, port, token)."""
    token = token or secrets.token_urlsafe(32)
    runner = web.AppRunner(make_app(svc, token))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    if write_file:
        info = json.dumps({"port": port, "token": token, "pid": os.getpid()})
        for f in (SERVE_FILE, CHANNEL_SERVE_FILE):  # second copy: where the Claude Code channel looks
            f.parent.mkdir(parents=True, exist_ok=True)
            tmp = f.with_suffix(".tmp")
            tmp.write_text(info, encoding="utf-8")
            os.replace(tmp, f)
    return runner, port, token


def remove_serve_file() -> None:
    SERVE_FILE.unlink(missing_ok=True)
    CHANNEL_SERVE_FILE.unlink(missing_ok=True)
