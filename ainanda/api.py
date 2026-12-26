"""Local API for coordinator sessions (the ainanda channel plugin and its hooks). 127.0.0.1 only, bearer token.

Port + token: run/ainanda.json and ~/.claude/channels/ainanda/serve.json (the plugin reads the second one).
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import secrets
from typing import TYPE_CHECKING

from aiohttp import web

from .config import CHANNEL_SERVE_FILE, SERVE_FILE

log = logging.getLogger("ainanda")
PING_S = 15.0

if TYPE_CHECKING:
    from .service import Service


def make_app(svc: "Service", token: str) -> web.Application:
    hub = svc.hub

    @web.middleware
    async def guard(request: web.Request, handler):
        if not hmac.compare_digest(request.headers.get("Authorization", ""), f"Bearer {token}"):
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        try:
            return await handler(request)
        except PermissionError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=403)
        except KeyError as e:
            return web.json_response({"ok": False, "error": f"not found: {e}"}, status=404)
        except (ValueError, TypeError) as e:
            return web.json_response({"ok": False, "error": f"bad request: {e}"}, status=400)
        except RuntimeError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=503)
        except web.HTTPException:
            raise
        except Exception as e:  # noqa: BLE001
            # aiohttp's own 500 has no reason in it, and its log goes nowhere under pythonw
            log.exception("API %s %s failed", request.method, request.path)
            return web.json_response({"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}, status=500)

    async def body(request) -> dict:
        try:
            d = await request.json()
        except Exception:  # noqa: BLE001
            raise ValueError("JSON body required")
        if not isinstance(d, dict):
            raise ValueError("JSON object required")
        if d.get("coord_id"):
            c = hub.coords.get(str(d["coord_id"]))
            if c:
                hub.touch(c)  # any tool call from a session = it is working
        return d

    def need(d: dict, k: str) -> str:
        v = d.get(k)
        if not isinstance(v, str) or not v.strip():
            raise ValueError(f"'{k}' (non-empty string) required")
        return v

    async def h_events(request: web.Request):
        q = request.query
        try:
            started = float(q.get("started", "0") or 0)
            pid = int(q.get("pid", "0") or 0)
            cpid = int(q.get("claude_pid", "0") or 0)
        except ValueError:
            raise ValueError("started/pid must be numbers")
        c = hub.register(q.get("project", ""), q.get("cwd", ""), started, pid, cpid, q.get("name", ""),
                         session_id=q.get("session_id", ""), key=q.get("key", ""))
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
        await resp.prepare(request)
        queue = hub.connect(c)
        n, ev = 0, None
        try:
            await resp.write(b": connected\n\n")
            while True:
                try:
                    ev = await asyncio.wait_for(queue.get(), timeout=PING_S)
                    n += 1
                    await resp.write(f"id: {n}\nevent: {ev['type']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n".encode())
                    ev = None
                except asyncio.TimeoutError:
                    await resp.write(b": ping\n\n")
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            hub.disconnect(c, queue, ev)
        return resp

    async def h_hook(request):
        d = await body(request)
        ev = need(d, "event")
        sid = str(d.get("session_id", ""))
        if ev == "session_start":
            c = hub.link_session(int(d.get("claude_pid") or 0), sid, str(d.get("transcript_path", "")), str(d.get("cwd", "")))
            return web.json_response({"ok": True, "coord_id": c.id if c else None})
        c = hub.activity(sid, ev)
        return web.json_response({"ok": True, "coord_id": c.id if c else None})

    async def h_ack(request):
        d = await body(request)
        ids = d.get("relay_ids") or []
        if not isinstance(ids, list):
            raise ValueError("'relay_ids' (list) required")
        n = hub.ack([str(i) for i in ids], str(d.get("coord_id", "")))
        await svc.engine.relays_acked(hub.take_acked())
        return web.json_response({"ok": True, "acked": n})

    async def h_reply(request):
        d = await body(request)
        r = hub.relays.get(need(d, "relay_id"))
        if r is None:
            raise KeyError(d["relay_id"])
        if d.get("urgent"):
            r.urgent = True
        ids = await svc.engine.deliver(r, need(d, "text"), style=str(d.get("style") or "verbatim"),
                                       files=d.get("files") or None)
        hub.answered(r.id, str(d.get("coord_id", "")), final=bool(d.get("final", True)), text=d["text"])
        return web.json_response({"ok": True, "relay_id": r.id, "message_ids": ids, "status": r.status})

    async def h_post(request):
        d = await body(request)
        chat = need(d, "chat_id")
        if chat.startswith("telegram:"):   # telegram:<name> of [team] in tgcall's config.toml
            ids = await svc.platform("telegram").send(chat.split(":", 1)[1], need(d, "text"), files=d.get("files") or None)
        elif chat in ("telegram", "owner"):
            ids = await svc.platform("telegram").send("owner", need(d, "text"), files=d.get("files") or None)
        else:
            ids = await svc.platform("discord").send(chat, need(d, "text"), reply_to=d.get("reply_to") or None,
                                                     files=d.get("files") or None)
        return web.json_response({"ok": True, "message_ids": ids})

    async def h_react(request):
        d = await body(request)
        await svc.platform("discord").react(need(d, "chat_id"), need(d, "message_id"), need(d, "emoji"))
        return web.json_response({"ok": True})

    async def h_edit(request):
        d = await body(request)
        await svc.platform("discord").edit(need(d, "chat_id"), need(d, "message_id"), need(d, "text"))
        return web.json_response({"ok": True})

    async def h_fetch(request):
        d = await body(request)
        msgs = await svc.platform("discord").fetch(need(d, "chat_id"), int(d.get("limit", 20)))
        return web.json_response({"ok": True, "messages": msgs})

    async def h_send(request):
        d = await body(request)
        c = hub.send_to_session(str(d.get("coord_id", "")), need(d, "to"), need(d, "text"))
        if c is None:
            return web.json_response({"ok": False, "error": "no live session matches"}, status=404)
        return web.json_response({"ok": True, "delivered_to": c.id})

    async def h_handover(request):
        d = await body(request)
        c = await hub.handover(need(d, "relay_id"), need(d, "to"), str(d.get("note", "")))
        return web.json_response({"ok": True, "assigned_to": c.id if c else None,
                                  "queued": c is None})

    async def h_voice_static(request):
        """For the voice brain in tgcall-serve: the shared persona with the voice layer + knowledge (cached there)."""
        from . import persona
        gender = request.query.get("gender", "male")
        return web.json_response({"system": persona.system_text("voice", svc.k.static_text(), gender, web=svc.s.web_enabled),
                                  "web": svc.s.web_enabled, "web_who": svc.s.web_who,
                                  "projects": sorted(svc.s.projects), "default_project": svc.s.tg_project,
                                  "model": svc.s.voice_model})

    async def h_voice_state(request):
        """Per turn: where a relay would go now + this call's relays and their status."""
        from . import persona
        tg = svc.platforms.get("telegram")
        call = getattr(tg, "call_id", "") or "-"
        projects = sorted(svc.s.projects)
        return web.json_response({
            "call_id": call if call != "-" else None,
            "state": persona.state_block(hub, projects, call_key=call),
            "where": {p: hub.where(p)["text"] for p in projects}})

    async def h_voice_search(request):
        """A general question from a call: searched by a separate model call, answered in a sentence or two. The
        search is dropped when the caller hung up on us (he interrupted, or a speculative turn was thrown away)."""
        d = await body(request)
        task = asyncio.create_task(svc.voice_search.ask(need(d, "query"), is_owner=bool(d.get("is_owner", True))))
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=0.2)
                if request.transport is None or request.transport.is_closing():
                    break
        finally:
            if not task.done():
                task.cancel()
        if not task.done():
            return web.json_response({"ok": False, "error": "cancelled"}, status=499)
        return web.json_response(task.result())

    async def h_status(request):
        return web.json_response(svc.status())

    async def h_sessions(request):
        return web.json_response({"ok": True, "sessions": hub.sessions()})

    async def h_relays(request):
        return web.json_response({"ok": True, "open": [
            {"id": r.id, "project": r.project, "status": r.status, "coord_id": r.coord_id, "source": r.source,
             "author": r.author_name, "kind": r.kind, "summary": r.summary} for r in hub.open_relays()]})

    app = web.Application(middlewares=[guard])
    app.add_routes([
        web.get("/coord/events", h_events), web.post("/coord/hook", h_hook), web.post("/coord/ack", h_ack), web.post("/coord/reply", h_reply),
        web.post("/coord/post", h_post), web.post("/coord/react", h_react), web.post("/coord/edit", h_edit),
        web.post("/coord/fetch", h_fetch), web.post("/coord/send", h_send), web.post("/coord/handover", h_handover),
        web.get("/voice/static", h_voice_static), web.get("/voice/state", h_voice_state),
        web.post("/voice/search", h_voice_search),
        web.get("/status", h_status), web.get("/sessions", h_sessions), web.get("/relays", h_relays),
    ])
    return app


async def start_api(svc: "Service", port: int = 0, token: str | None = None, write_file: bool = True):
    token = token or secrets.token_urlsafe(32)
    runner = web.AppRunner(make_app(svc, token))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    if write_file:
        info = json.dumps({"port": port, "token": token, "pid": os.getpid()})
        for f in (SERVE_FILE, CHANNEL_SERVE_FILE):
            f.parent.mkdir(parents=True, exist_ok=True)
            tmp = f.with_suffix(".tmp")
            tmp.write_text(info, encoding="utf-8")
            os.replace(tmp, f)
    return runner, port, token


def remove_serve_file() -> None:
    SERVE_FILE.unlink(missing_ok=True)
    CHANNEL_SERVE_FILE.unlink(missing_ok=True)
