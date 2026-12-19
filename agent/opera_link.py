"""A small background connector between Othos and the user's already-open Opera (no second Opera in memory).

Why it exists: Opera's no-flag remote debugging (the checkbox on opera://inspect/#remote-debugging) asks the user to press
Allow on every NEW connection, and Othos runs each call in a new process. This program makes the one connection, holds it
(the user presses Allow once per Opera session) and answers Othos on 127.0.0.1:9333. Othos starts it when it needs it
(opera_browser.link_search) and it ends itself when Opera's connection closes.

Each request gets a tab of its own, opened and closed again: the user's own tabs are never navigated or closed.
    GET  /status            -> {"connected": bool}
    POST /search {query, n, recent} -> {"results": [{title, url, content}]}
    POST /read   {url}      -> {"text": "..."}
    POST /show   {url}      -> opens the page in a tab and LEAVES it open (e.g. to solve a robot check by hand)
Loopback only. Run:  python opera_link.py
"""
from __future__ import annotations

import asyncio
import itertools
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlparse

import aiohttp
from aiohttp import web

import opera_browser as ob

LINK_PORT = int(os.getenv("OPERA_LINK_PORT", "9333"))
PROFILE_DIR = Path(os.getenv("OPERA_PROFILE_DIR") or Path(os.environ.get("APPDATA", str(Path.home()))) / "Opera Software" / "Opera Stable")
LOAD_WAIT_S = 8
CALL_TIMEOUT_S = 15


class LinkError(Exception):
    pass


def active_port_file(profile: Path = PROFILE_DIR):
    """(port, path) from Opera's DevToolsActivePort file (line 1 the port, line 2 the browser socket path), or None."""
    try:
        lines = (profile / "DevToolsActivePort").read_text(encoding="utf-8").splitlines()
        return int(lines[0].strip()), lines[1].strip()
    except (OSError, ValueError, IndexError):
        return None


class BrowserLink:
    """One browser-level DevTools WebSocket, with commands matched to their answers."""
    def __init__(self):
        self.ws, self.session, self.connected, self.pending = None, None, False, {}
        self._ids, self._reader = itertools.count(1), None
        self.closed = asyncio.Event()

    async def connect(self, port: int, path: str, session: aiohttp.ClientSession):
        # this call waits for the user to press Allow in Opera (no limit: the dialog stays until answered)
        self.ws = await session.ws_connect(f"ws://127.0.0.1:{port}{path}", heartbeat=30, max_msg_size=0)
        self.connected = True
        self._reader = asyncio.create_task(self._read())

    async def _read(self):
        try:
            async for m in self.ws:
                if m.type == aiohttp.WSMsgType.TEXT:
                    d = json.loads(m.data)
                    fut = self.pending.pop(d.get("id"), None)
                    if fut and not fut.done():
                        if "error" in d:
                            fut.set_exception(LinkError(d["error"].get("message", "refused")))
                        else:
                            fut.set_result(d.get("result", {}))
        finally:
            self.connected = False
            for f in self.pending.values():
                if not f.done():
                    f.set_exception(LinkError("Opera closed the connection"))
            self.pending.clear()
            self.closed.set()

    async def call(self, method: str, params: dict | None = None, session_id: str | None = None) -> dict:
        if not self.connected:
            raise LinkError("not connected to Opera")
        mid = next(self._ids)
        fut = asyncio.get_running_loop().create_future()
        self.pending[mid] = fut
        msg = {"id": mid, "method": method, "params": params or {}}
        if session_id:
            msg["sessionId"] = session_id
        await self.ws.send_str(json.dumps(msg))
        try:
            return await asyncio.wait_for(fut, CALL_TIMEOUT_S)
        except asyncio.TimeoutError:
            self.pending.pop(mid, None)
            raise LinkError("Opera didn't answer in time") from None

    async def eval(self, sid: str, expression: str):
        r = await self.call("Runtime.evaluate", {"expression": expression, "returnByValue": True, "awaitPromise": True}, sid)
        if r.get("exceptionDetails"):
            raise LinkError("that page didn't let me do that")
        return r.get("result", {}).get("value")

    async def with_tab(self, url: str, work, keep_open: bool = False):
        """Open a tab of our own at `url`, run work(session_id) on it, close it again (only that tab)."""
        if urlparse(url).scheme not in ("http", "https"):
            raise LinkError("only http and https addresses")
        tid = (await self.call("Target.createTarget", {"url": "about:blank", "background": True}))["targetId"]   # no focus steal
        try:
            sid = (await self.call("Target.attachToTarget", {"targetId": tid, "flatten": True}))["sessionId"]
            await self.call("Page.navigate", {"url": url}, sid)
            for _ in range(int(LOAD_WAIT_S / 0.2)):
                if await self.eval(sid, "document.readyState") == "complete":
                    break
                await asyncio.sleep(0.2)
            return await work(sid)
        finally:
            if not keep_open:
                try:
                    await self.call("Target.closeTarget", {"targetId": tid})
                except LinkError:
                    pass


def make_app(link: BrowserLink) -> web.Application:
    async def status(_):
        return web.json_response({"connected": link.connected})

    async def search(request):
        body = await request.json()
        q, n, recent = str(body.get("query", "")), int(body.get("n", 5)), bool(body.get("recent"))
        shaped, err = [], None
        for eng in ob.engine_order(visible=True):   # Bing, Google, DuckDuckGo; last good first
            async def work(sid, js=eng[3]):
                return await link.eval(sid, js)
            try:
                shaped = ob.shape_results(await link.with_tab(ob.engine_url(eng, q, recent), work), n)
            except LinkError as e:
                err = str(e)
                if not link.connected:
                    break
                continue
            if shaped:
                ob._last_good[0] = eng[0]
                break
        if not shaped and err and not link.connected:
            return web.json_response({"error": err}, status=502)
        return web.json_response({"results": shaped})

    async def read(request):
        body = await request.json()

        async def work(sid):
            return await link.eval(sid, "document.body ? document.body.innerText : ''")
        try:
            text = await link.with_tab(str(body.get("url", "")), work)
        except LinkError as e:
            return web.json_response({"error": str(e)}, status=502)
        return web.json_response({"text": (text or "")[:8000]})

    async def show(request):
        body = await request.json()

        async def work(sid):
            return True
        try:
            await link.with_tab(str(body.get("url", "")), work, keep_open=True)
        except LinkError as e:
            return web.json_response({"error": str(e)}, status=502)
        return web.json_response({"shown": True})

    app = web.Application()
    app.add_routes([web.get("/status", status), web.post("/search", search), web.post("/read", read),
                    web.post("/show", show)])
    return app


async def run(port: int = LINK_PORT, profile: Path = PROFILE_DIR) -> int:
    found = active_port_file(profile)
    if not found:
        print("Opera's remote debugging isn't on (no DevToolsActivePort).", flush=True)
        return 2
    link = BrowserLink()
    runner = web.AppRunner(make_app(link))
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()     # status answers "not connected" while Allow is pending
    try:
        async with aiohttp.ClientSession() as session:
            try:
                await link.connect(found[0], found[1], session)
            except (aiohttp.ClientError, OSError) as e:      # Opera closed, or Allow was refused
                print(f"couldn't connect to Opera: {e}", flush=True)
                return 3
            await link.closed.wait()                         # Opera ended the connection: this program ends too
    finally:
        await runner.cleanup()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
