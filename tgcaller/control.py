"""Sync-free helper to talk to a running service (used by the tgcall CLI)."""
from __future__ import annotations

import json

import aiohttp

from .config import SERVE_FILE


def read_serve_info() -> dict | None:
    try:
        d = json.loads(SERVE_FILE.read_text(encoding="utf-8"))
        return d if d.get("port") and d.get("token") else None
    except Exception:  # noqa: BLE001
        return None


class Control:
    def __init__(self, port: int, token: str):
        self.base = f"http://127.0.0.1:{port}"
        self.h = {"Authorization": f"Bearer {token}"}

    @classmethod
    async def discover(cls) -> "Control | None":
        info = read_serve_info()
        if not info:
            return None
        c = cls(info["port"], info["token"])
        try:
            await c.request("GET", "/status", timeout=2)
            return c
        except Exception:  # noqa: BLE001
            return None  # stale file: service is not running

    async def request(self, method: str, path: str, payload: dict | None = None, timeout: float | None = None) -> dict:
        t = aiohttp.ClientTimeout(total=timeout)
        async with aiohttp.ClientSession(timeout=t) as s:
            async with s.request(method, self.base + path, json=payload, headers=self.h) as r:
                data = await r.json()
                if r.status >= 400 and isinstance(data, dict):
                    data.setdefault("ok", False)
                    data["http"] = r.status
                return data
