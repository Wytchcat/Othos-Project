"""Drive the separate AI-only Opera profile from Othos, over Opera's remote-debugging port (Chrome DevTools Protocol).

Why this and not a full MCP client: the tool Opera ships (opera-devtools-mcp) is a thin layer over this same port, so Othos
talks to the port itself. That needs no Node, no extra program running and no new packages (aiohttp is already installed).

Safety rules built in:
- Loopback only. Any host other than 127.0.0.1 / localhost / ::1 is refused.
- Only the AI-only profile. the user's everyday Opera is never started with a debug port, so it can't be reached from here.
- Not wired into the live agent yet: nothing imports this until the user says so (Dec 16).

Use: `async with OperaBrowser() as b: await b.navigate("https://example.com"); text = await b.page_text()`.
Run the browser with opera-ai-profile.cmd (it sets --user-data-dir to the AI-only folder and --remote-debugging-port=9222).
"""
from __future__ import annotations

import asyncio
import itertools
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, quote_plus, unquote, urlparse

import aiohttp

DEFAULT_PORT = 9222
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
TIMEOUT = 15


class OperaBrowserError(Exception):
    """Plain-words failure, safe to say aloud."""


def check_local(host: str) -> str:
    if host not in LOCAL_HOSTS:
        raise OperaBrowserError(f"I only talk to the AI browser on this computer, not {host}.")
    return host


class OperaBrowser:
    def __init__(self, host: str = "127.0.0.1", port: int = DEFAULT_PORT, session: aiohttp.ClientSession | None = None):
        self.host, self.port = check_local(host), int(port)
        self._own_session = session is None
        self._session = session
        self._ws = None
        self._ids = itertools.count(1)

    @property
    def base(self) -> str:
        return f"http://{self.host}:{self.port}"

    async def __aenter__(self):
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT))
        return self

    async def __aexit__(self, *exc):
        await self.close()

    async def close(self):
        if self._ws is not None and not self._ws.closed:
            await self._ws.close()
        self._ws = None
        if self._own_session and self._session is not None:
            await self._session.close()
            self._session = None

    # ------------------------------------------------------------ tabs
    async def tabs(self) -> list[dict]:
        """Open pages: [{"id", "title", "url", "ws"}]."""
        try:
            async with self._session.get(f"{self.base}/json/list") as r:
                items = await r.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
            raise OperaBrowserError("The AI browser isn't running. Start it with opera-ai-profile.cmd.") from None
        return [{"id": t["id"], "title": t.get("title", ""), "url": t.get("url", ""), "ws": t.get("webSocketDebuggerUrl", "")}
                for t in items if t.get("type") == "page"]

    async def new_tab(self) -> dict:
        """Open a blank tab of our own and connect to it, so a page the user has open is never navigated away.
        Everything Othos does goes in this tab; close_tab() removes it afterwards."""
        try:
            async with self._session.put(f"{self.base}/json/new?about:blank") as r:
                t = await r.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError):
            raise OperaBrowserError("I couldn't open a tab in the AI browser.") from None
        if not t.get("webSocketDebuggerUrl"):
            raise OperaBrowserError("I couldn't open a tab in the AI browser.")
        if self._ws is not None and not self._ws.closed:
            await self._ws.close()
        self._ws = await self._session.ws_connect(t["webSocketDebuggerUrl"])
        self._own_tab = t["id"]
        return t

    async def close_tab(self) -> None:
        """Close the tab new_tab() opened (never any other)."""
        tab, self._own_tab = getattr(self, "_own_tab", None), None
        if self._ws is not None and not self._ws.closed:
            await self._ws.close()
        self._ws = None
        if tab:
            try:
                async with self._session.get(f"{self.base}/json/close/{tab}") as r:
                    await r.read()
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                pass

    async def attach(self, tab_id: str | None = None):
        """Connect to a page (the first one when no id is given)."""
        pages = await self.tabs()
        if tab_id:
            pages = [p for p in pages if p["id"] == tab_id]
        if not pages or not pages[0]["ws"]:
            raise OperaBrowserError("There's no open page in the AI browser.")
        if self._ws is not None and not self._ws.closed:
            await self._ws.close()
        self._ws = await self._session.ws_connect(pages[0]["ws"])
        return pages[0]

    async def _call(self, method: str, **params) -> dict:
        if self._ws is None or self._ws.closed:
            await self.attach()
        mid = next(self._ids)
        await self._ws.send_json({"id": mid, "method": method, "params": params})
        while True:
            try:
                msg = await asyncio.wait_for(self._ws.receive(), TIMEOUT)
            except asyncio.TimeoutError:
                raise OperaBrowserError("The AI browser didn't answer in time.") from None
            if msg.type != aiohttp.WSMsgType.TEXT:
                raise OperaBrowserError("The AI browser closed the connection.")
            data = json.loads(msg.data)
            if data.get("id") == mid:
                if "error" in data:
                    raise OperaBrowserError(data["error"].get("message", "The AI browser refused that."))
                return data.get("result", {})

    async def _eval(self, expression: str):
        res = await self._call("Runtime.evaluate", expression=expression, returnByValue=True, awaitPromise=True)
        if res.get("exceptionDetails"):
            raise OperaBrowserError("That page didn't let me do that.")
        return res.get("result", {}).get("value")

    # ------------------------------------------------------------ actions
    async def navigate(self, url: str) -> str:
        if urlparse(url).scheme not in ("http", "https"):
            raise OperaBrowserError("I only open web addresses that start with http or https.")
        await self._call("Page.navigate", url=url)
        for _ in range(30):                      # wait up to ~6 s for the page to finish loading
            if await self._eval("document.readyState") == "complete":
                break
            await asyncio.sleep(0.2)
        return await self._eval("location.href") or url

    async def page_text(self, limit: int = 8000) -> str:
        text = await self._eval("document.body ? document.body.innerText : ''") or ""
        return text[:limit]

    async def click_text(self, label: str) -> bool:
        """Click the first link or button whose visible text contains `label`. True if one was found."""
        js = ("(() => { const want = %s.toLowerCase();"
              " const el = [...document.querySelectorAll('a,button,[role=button],input[type=submit]')]"
              ".find(e => (e.innerText || e.value || '').toLowerCase().includes(want));"
              " if (!el) return false; el.click(); return true; })()") % json.dumps(label)
        return bool(await self._eval(js))

    async def screenshot_png_b64(self) -> str:
        return (await self._call("Page.captureScreenshot", format="png")).get("data", "")


# ---------------------------------------------------------------- start on demand, close after
OPERA_EXE = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Opera" / "opera.exe"
AI_PROFILE = Path(os.environ.get("USERPROFILE", str(Path.home()))) / "opera-ai" / "profile"   # never the everyday profile
START_WAIT_S = 25


def launch_command(port: int = DEFAULT_PORT) -> list[str]:
    """Same flags as opera-ai-profile.cmd: the AI-only profile, the debug port on this computer only."""
    return [str(OPERA_EXE), f"--user-data-dir={AI_PROFILE}", f"--remote-debugging-port={port}",
            "--remote-debugging-address=127.0.0.1", "--no-first-run", "--no-default-browser-check"]


class _HiddenProc:
    """The AI Opera running on a hidden Windows desktop of its own, so no window of it can reach the user's screen."""
    def __init__(self, pid, desktop, close_desktop):
        self.pid, self._desktop, self._close_desktop = pid, desktop, close_desktop

    def close(self):
        d, self._desktop = self._desktop, None
        if d:
            self._close_desktop(d)


def _start_hidden_windows(cmd: list[str]) -> _HiddenProc:
    """CreateDesktop + CreateProcess with lpDesktop, the same method the tests use (tests/hidden_desktop.py): the desktop
    is never switched to, so nothing shows. Opera ignores window-position and minimized flags, so this is the way."""
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class STARTUPINFOW(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
                    ("lpTitle", wintypes.LPWSTR), ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                    ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD), ("dwXCountChars", wintypes.DWORD),
                    ("dwYCountChars", wintypes.DWORD), ("dwFillAttribute", wintypes.DWORD),
                    ("dwFlags", wintypes.DWORD), ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                    ("lpReserved2", ctypes.c_void_p), ("hStdInput", wintypes.HANDLE),
                    ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE)]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                    ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]

    user32.CreateDesktopW.restype = wintypes.HANDLE
    user32.CreateDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p, wintypes.DWORD,
                                      wintypes.DWORD, ctypes.c_void_p]
    user32.CloseDesktop.argtypes = [wintypes.HANDLE]
    kernel32.CreateProcessW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
                                        wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
                                        ctypes.POINTER(STARTUPINFOW), ctypes.POINTER(PROCESS_INFORMATION)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    name = f"othos-ai-opera-{os.getpid()}"
    d = user32.CreateDesktopW(name, None, None, 0, 0x10000000, None)      # GENERIC_ALL
    if not d:
        raise OperaBrowserError("I couldn't start the AI browser out of sight.")
    si = STARTUPINFOW()
    si.cb = ctypes.sizeof(si)
    si.lpDesktop = "winsta0\\" + name
    pi = PROCESS_INFORMATION()
    buf = ctypes.create_unicode_buffer(subprocess.list2cmdline(cmd))
    if not kernel32.CreateProcessW(None, buf, None, None, False, 0x08000000 | 0x00000400,   # no console, unicode env
                                   None, None, ctypes.byref(si), ctypes.byref(pi)):
        user32.CloseDesktop(d)
        raise OperaBrowserError("I couldn't start the AI browser out of sight.")
    kernel32.CloseHandle(pi.hProcess)
    kernel32.CloseHandle(pi.hThread)
    return _HiddenProc(pi.dwProcessId, d, user32.CloseDesktop)


def _start(cmd: list[str]):
    """Start the AI Opera. On Windows always on a hidden desktop (never on the user's screen); elsewhere, plain."""
    if os.name == "nt":
        return _start_hidden_windows(cmd)
    return subprocess.Popen(cmd)


async def _is_up(port: int) -> bool:
    try:
        async with OperaBrowser(port=port) as b:
            await b.tabs()
        return True
    except OperaBrowserError:
        return False


def _stop(proc) -> None:
    """Close the Opera this code started (its whole process tree), by its own pid and nothing else."""
    try:
        import psutil
        parent = psutil.Process(proc.pid)
        for p in parent.children(recursive=True) + [parent]:
            try:
                p.terminate()
            except psutil.Error:
                pass
    except Exception:
        try:
            proc.terminate()
        except (OSError, AttributeError):
            pass
    if hasattr(proc, "close"):
        proc.close()       # the hidden desktop goes with it


async def read_page(url: str, port: int = DEFAULT_PORT, launcher=None, stopper=_stop, wait_s: float = START_WAIT_S) -> str:
    """Open `url` in the AI-only Opera and return its text. Starts that Opera if it isn't running and closes it again
    afterwards; an Opera that was already running is left running."""
    proc = None
    try:
        if not await _is_up(port):
            if launcher is None and not OPERA_EXE.exists():
                raise OperaBrowserError("Opera isn't installed where I expected it.")
            proc = (launcher or _start)(launch_command(port))
            for _ in range(int(wait_s / 0.5)):
                if await _is_up(port):
                    break
                await asyncio.sleep(0.5)
            else:
                raise OperaBrowserError("The AI browser didn't start in time.")
        async with OperaBrowser(port=port) as b:
            await b.new_tab()
            try:
                await b.navigate(url)
                return await b.page_text()
            finally:
                await b.close_tab()
    finally:
        if proc is not None:
            stopper(proc)


# ---------------------------------------------------------------- web search through the AI-only Opera
# One search results page is loaded and read (title, address, snippet); the same shape Tavily and Brave gave Othos:
# {"results": [{"title", "url", "content"}], "answer": None}. The browser starts on the first search and closes after
# IDLE_S seconds without one, because it takes about 1 GB of memory.
SEARCH_URL = "https://html.duckduckgo.com/html/?q={q}"      # kept for callers that name it; ENGINES is what searches use
SEARCH_RECENT = "&df=w"            # past week, for news-style questions
IDLE_S = 90
# The separate AI Opera (about 1 GB) is OFF unless OPERA_AI_FALLBACK=on is set in .env: the user wants only their own open Opera.
AI_FALLBACK = os.getenv("OPERA_AI_FALLBACK", "").strip().lower() == "on"
_RESULTS_JS = """(() => [...document.querySelectorAll('.result')].map(r => {
  const a = r.querySelector('a.result__a'), s = r.querySelector('.result__snippet');
  return a ? {title: (a.innerText || '').trim(), href: a.href, snippet: s ? (s.innerText || '').trim() : ''} : null;
}).filter(x => x))()"""
_BING_JS = """(() => [...document.querySelectorAll('li.b_algo')].map(r => {
  const a = r.querySelector('h2 a'), s = r.querySelector('.b_caption p, p');
  return a ? {title: (a.innerText || '').trim(), href: a.href, snippet: s ? (s.innerText || '').trim() : ''} : null;
}).filter(x => x))()"""
_GOOGLE_JS = """(() => [...document.querySelectorAll('#search a')].filter(a => a.querySelector('h3')).map(a => {
  const box = a.closest('div[data-hveid]'), s = box ? box.querySelector('.VwiC3b, [data-sncf]') : null;
  return {title: a.querySelector('h3').innerText.trim(), href: a.href, snippet: s ? (s.innerText || '').trim() : ''};
}))()"""
# (name, address with {q}, what is added for news-style asks (past week), script that reads the results page).
# Order is the user's (Dec 18): Bing first as the least likely to put up a robot check, then Google, then DuckDuckGo.
# The engine that last gave results is tried first next time.
ENGINES = [
    ("bing", "https://www.bing.com/search?q={q}", "&filters=ex1%3a%22ez2%22", _BING_JS),
    ("google", "https://www.google.com/search?q={q}", "&tbs=qdr:w", _GOOGLE_JS),
    ("duckduckgo", "https://html.duckduckgo.com/html/?q={q}", "&df=w", _RESULTS_JS),
]
_last_good = [None]


def engine_order(visible: bool = False) -> list[tuple]:
    """Engines in the order to try (visible: a tab in the user's own Opera; same order either way)."""
    first = _last_good[0]
    return sorted(ENGINES, key=lambda e: 0 if e[0] == first else 1)     # sorted() is stable: the rest keep their order


def engine_url(engine: tuple, query: str, recent: bool) -> str:
    return engine[1].format(q=quote_plus(query)) + (engine[2] if recent else "")


def real_url(href: str) -> str:
    """DuckDuckGo wraps each result address as //duckduckgo.com/l/?uddg=<address>; give back the address itself."""
    if "bing.com/ck/a" in href:                      # Bing: u=a1 + the address, base64
        got = parse_qs(urlparse(href).query).get("u")
        if got and got[0][:2] == "a1":
            import base64
            raw = got[0][2:]
            try:
                return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                return href
    if "duckduckgo.com/l/" in href:
        got = parse_qs(urlparse(href).query).get("uddg")
        if got:
            return unquote(got[0])
    return href


def shape_results(rows: list[dict], n: int) -> list[dict]:
    """Rows from the page -> Othos result dicts: no ads, no repeats, no search-engine pages, at most n."""
    out, seen = [], set()
    for r in rows or []:
        url = real_url(r.get("href", ""))
        host = urlparse(url).netloc.lower()
        if (urlparse(url).scheme not in ("http", "https") or not host or host.endswith(("duckduckgo.com", "bing.com", "google.com"))
                or "y.js" in url or url in seen):
            continue
        seen.add(url)
        out.append({"title": r.get("title", ""), "url": url, "content": r.get("snippet", "")})
        if len(out) >= n:
            break
    return out


# ---------------------------------------------------------------- the user's own open Opera, through opera_link.py
LINK_PORT = int(os.getenv("OPERA_LINK_PORT", "9333"))
LINK_START_WAIT_S = 8        # after starting the connector: how long to wait for the user's Allow before moving on
_link_proc = [None]


class _NoPoll:
    """Stands in for a connector started through cmd (which exits at once): its state can't be polled."""
    pid = None

    def poll(self):
        return None


def _spawn_link(cmd: list[str]):
    """Start opera_link.py so that it OUTLIVES Othos: no console window, and not a child of the Othos process, so stopping or
    restarting Othos (taskkill /T on its tree) doesn't end it and the user doesn't have to press Allow again."""
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
          "cwd": str(Path(__file__).resolve().parent)}
    if os.name == "nt":
        # `start /B` through cmd: cmd exits at once, so the connector's parent is gone and the tree kill can't reach it
        subprocess.Popen(["cmd", "/c", "start", "", "/B"] + cmd, creationflags=0x08000000, **kw)   # CREATE_NO_WINDOW
        return _NoPoll()
    return subprocess.Popen(cmd, start_new_session=True, **kw)


_link_skip_until = [0.0]      # after a failed start, don't try again for a minute (Opera's debugging is off, say)
_PROFILE = Path(os.getenv("OPERA_PROFILE_DIR") or Path(os.environ.get("APPDATA", str(Path.home()))) / "Opera Software" / "Opera Stable")


async def _link_status(session, port: int):
    """True connected, False running but waiting for Allow, None not running."""
    try:    # a closed local port can take 2 s to refuse on Windows; the running connector answers in milliseconds
        async with session.get(f"http://127.0.0.1:{port}/status", timeout=aiohttp.ClientTimeout(total=0.5)) as r:
            return bool((await r.json(content_type=None)).get("connected"))
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError):
        return None


async def link_search(query: str, n: int = 5, recent: bool = False, port: int = LINK_PORT, spawn=None,
                      wait_s: float = LINK_START_WAIT_S, profile: Path | None = None) -> list[dict]:
    """Results from a tab in the user's already-open Opera (nothing extra in memory). Raises OperaBrowserError at once when
    that isn't possible (Opera's debugging is off, or Allow hasn't been pressed) so the caller can move on."""
    if not (profile or _PROFILE).joinpath("DevToolsActivePort").exists():     # Opera's switch is off (or Opera is closed)
        raise OperaBrowserError("Your Opera's remote debugging isn't on.")      # nothing to ask, no waiting
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
        state = await _link_status(session, port)
        if state is None:                                  # not running: start it, give the user a moment to press Allow
            if time.monotonic() < _link_skip_until[0]:
                raise OperaBrowserError("Your Opera's remote debugging isn't on.")
            proc = (spawn or _spawn_link)([sys.executable, str(Path(__file__).resolve().parent / "opera_link.py")])
            _link_proc[0] = proc
            for _ in range(int(wait_s / 0.25)):
                await asyncio.sleep(0.25)
                state = await _link_status(session, port)
                if state:
                    break
                if state is None and getattr(proc, "poll", lambda: None)() is not None:
                    _link_skip_until[0] = time.monotonic() + 60
                    raise OperaBrowserError("Opera's remote debugging isn't on.")
            if state is None:
                _link_skip_until[0] = time.monotonic() + 60
                raise OperaBrowserError("The Opera connector didn't start.")
        if not state:
            raise OperaBrowserError("Your Opera is waiting for Allow.")
        async with session.post(f"http://127.0.0.1:{port}/search", json={"query": query, "n": n, "recent": recent}) as r:
            body = await r.json(content_type=None)
            if r.status != 200:
                raise OperaBrowserError(body.get("error", "Your Opera couldn't search."))
            return body.get("results", [])


class _Shared:
    """The one AI Opera Othos starts for searching, kept for IDLE_S seconds after the last search."""
    def __init__(self):
        self.proc, self.timer, self.lock = None, None, None


_shared = _Shared()


async def search(query: str, n: int = 5, recent: bool = False, port: int = DEFAULT_PORT, launcher=None,
                 stopper=_stop, idle_s: float | None = None, wait_s: float = START_WAIT_S, use_link: bool = True,
                 link_port: int = LINK_PORT, link_spawn=None, link_wait_s: float = LINK_START_WAIT_S,
                 link_profile: Path | None = None, ai_fallback: bool | None = None) -> dict:
    """{"results": [...], "answer": None}. The user's own open Opera first (through opera_link.py); when that can't be
    used, the separate AI Opera only if OPERA_AI_FALLBACK=on. Raises OperaBrowserError (plain words) when neither can search."""
    if use_link:
        try:
            found = await link_search(query, n, recent, port=link_port, spawn=link_spawn, wait_s=link_wait_s,
                                      profile=link_profile)
            if found:
                return {"results": found, "answer": None}
        except OperaBrowserError:
            if not (AI_FALLBACK if ai_fallback is None else ai_fallback):
                raise       # no AI Opera: the caller (agent.py) moves on to Tavily/Brave
        else:
            if not (AI_FALLBACK if ai_fallback is None else ai_fallback):
                return {"results": [], "answer": None}
    if _shared.lock is None:
        _shared.lock = asyncio.Lock()
    async with _shared.lock:
        if _shared.timer is not None:
            _shared.timer.cancel()
            _shared.timer = None
        if not await _is_up(port):
            if launcher is None and not OPERA_EXE.exists():
                raise OperaBrowserError("Opera isn't installed where I expected it.")
            _shared.proc = (launcher or _start)(launch_command(port))
            for _ in range(int(wait_s / 0.5)):
                if await _is_up(port):
                    break
                await asyncio.sleep(0.5)
            else:
                shutdown(stopper)
                raise OperaBrowserError("The AI browser didn't start in time.")
        try:
            async with OperaBrowser(port=port) as b:
                await b.new_tab()          # its own tab: whatever the user has open stays as it is
                try:
                    shaped = []
                    for eng in engine_order():
                        await b.navigate(engine_url(eng, query, recent))
                        shaped = shape_results(await b._eval(eng[3]), n)
                        if shaped:
                            _last_good[0] = eng[0]
                            break
                finally:
                    await b.close_tab()
        finally:
            if _shared.proc is not None:     # only an Opera this code started is ever closed
                _shared.timer = asyncio.get_running_loop().call_later(IDLE_S if idle_s is None else idle_s,
                                                                      shutdown, stopper)
    return {"results": shaped, "answer": None}


def shutdown(stopper=_stop) -> None:
    """Close the AI Opera this code started (at call end, or after IDLE_S without a search)."""
    if _shared.timer is not None:
        _shared.timer.cancel()
        _shared.timer = None
    proc, _shared.proc = _shared.proc, None
    if proc is not None:
        stopper(proc)
