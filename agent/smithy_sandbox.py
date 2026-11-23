"""The Smithy: a build's tests, run in a throwaway Windows Sandbox (review step 3, OK'd Nov 14: "Your top pick").

The Smithy never runs anything on this PC. With `sandbox_tests: true` in smithy.json (off by default), a
build's test files may run inside Windows Sandbox:
- networking OFF, no clipboard, printer, microphone or camera; the Sandbox is thrown away afterwards
- only three folders are mapped: the build's files (read-only), Python (read-only, copied from Downloads only
  after it checks: the installer signed by the Python Software Foundation, the embeddable zip by its pinned
  SHA-256) and one output folder
- Python 3.12.10 is unzipped inside (or installed, when the zip isn't there or doesn't work), the build is copied
  to C:\\Work there, each test runs with a time limit, and only its output and exit code come back
- one Sandbox at a time: if one is already running (an installer test), the tests aren't run, and it says so
- the Sandbox opens a window while it runs (Windows needs a signed-in session to run anything in it)

Nothing from the Sandbox is applied, and the copied installer is deleted afterwards (the user's rule for kits).
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from contextvars import ContextVar
from pathlib import Path
from xml.sax.saxutils import escape

import worker_shared

log = logging.getLogger("worker")
steps = logging.getLogger("worker.step")
_NO_WINDOW = 0x08000000
PYTHON_SIGNER = "Python Software Foundation"
# what the build is about, in plain words ("academy lessons"), set by smithy_jobs once the plan is known, so a step
# line says what is being done for what (Nov 20, Othos main: voice reads the latest step aloud)
ABOUT: ContextVar[str] = ContextVar("smithy_about", default="")


def about() -> str:
    """" for the academy lessons" (or "" when not known), to put after a step's verb."""
    return f" for the {ABOUT.get()}" if ABOUT.get() else ""


def is_test(rel: str) -> bool:
    return bool(re.match(r"(?i)^(?:test_\w*|\w*_test)\.py$", Path(rel).name))


# ---------------------------------------------------------------- the Sandbox's window, minimized (Nov 22, the user:
# "always minimize sandbox windows automatically so that they don't keep blocking my screen"). A setting of The Smithy
# for every test run: smithy.json "sandbox_minimized" (on unless set to false). Each window is minimized once, without
# taking the focus, so it can be opened again from the taskbar to watch.
def minimize_wanted(cfg: dict) -> bool:
    return (cfg or {}).get("sandbox_minimized", True) is not False


def _is_sandbox_window(title: str, proc: str) -> bool:
    """A window of Windows Sandbox itself: a title, owned by one of its own programs (never a file called sandbox)."""
    p = (proc or "").lower()
    return bool((title or "").strip()) and (p.startswith("windowssandbox") or p == "wsb.exe")


def _minimize_sandbox_windows(seconds: float = 180) -> None:
    """For a few minutes after a Sandbox starts: each new Windows Sandbox window, minimized once. Never fails a run."""
    try:
        import ctypes
        from ctypes import wintypes

        import psutil
        user32 = ctypes.windll.user32
        proc_type = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        done: set[int] = set()
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            found: list[int] = []

            def look(hwnd, _):
                if hwnd in done or not user32.IsWindowVisible(hwnd):
                    return True
                n = user32.GetWindowTextLengthW(hwnd)
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                try:
                    name = psutil.Process(pid.value).name()
                except Exception:
                    name = ""
                if _is_sandbox_window(buf.value, name):
                    found.append(hwnd)
                return True
            user32.EnumWindows(proc_type(look), 0)
            for hwnd in found:
                user32.ShowWindow(hwnd, 7)                 # SW_SHOWMINNOACTIVE: minimized, the focus stays put
                done.add(hwnd)
                log.info("sandbox: its window was minimized")
            time.sleep(1)
    except Exception as e:                                 # never a reason for a test run to fail
        log.info("sandbox: couldn't minimize its window (%s)", e)


def _wsb(*args: str, timeout: float = 60) -> tuple[int, str]:
    try:
        p = subprocess.run(["wsb", *args], capture_output=True, text=True, timeout=timeout, creationflags=_NO_WINDOW)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except FileNotFoundError:
        return 127, "Windows Sandbox's wsb command isn't on this PC"
    except subprocess.TimeoutExpired:
        return 124, "wsb didn't answer in time"


def running() -> list[str]:
    code, out = _wsb("list", "--raw")
    if code != 0:
        return []
    try:
        data = json.loads(out)
        ids = data.get("WindowsSandboxEnvironments") or data.get("environments") or data
        return [str(x.get("Id") or x.get("id") or x) for x in ids] if isinstance(ids, list) else []
    except Exception:
        return re.findall(r"[0-9a-f]{8}-[0-9a-f-]{27}", out, re.I)


def _remember(path: Path, sid: str, add: bool) -> None:
    """The Sandboxes The Smithy started, and which run of it (process id) started each: started.json."""
    try:
        d = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        d = {}
    if add:
        d[sid] = os.getpid()
    else:
        d.pop(sid, None)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(d), encoding="utf-8")
    except OSError:
        pass


def _stop_leftovers(path: Path) -> list[str]:
    """Stop the Sandboxes an earlier run of The Smithy started and never stopped (Nov 16: closed mid-test at 8:03,
    its Sandbox kept running, and the next run's tests were skipped as "another Sandbox is running"). Only ones it
    recorded, from another run; one this run is using, or any Sandbox it didn't start, is left alone."""
    try:
        d = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        return []
    now = set(running())
    stopped = []
    for sid, pid in list(d.items()):
        if sid in now and pid != os.getpid():
            _wsb("stop", "--id", sid, timeout=120)
            log.info("Sandbox %s was left running by an earlier run of The Smithy; stopped it", sid)
            steps.info("A Sandbox left over from an earlier run was stopped, so the tests can run.")
            stopped.append(sid)
        if sid not in now or sid in stopped:
            d.pop(sid, None)
    try:
        path.write_text(json.dumps(d), encoding="utf-8")
    except OSError:
        pass
    return stopped


def _signed_by_python(path: Path) -> bool:
    ps = ("$s = Get-AuthenticodeSignature -LiteralPath $env:SMITHY_PY; "
          "if ($s.Status -eq 'Valid' -and $s.SignerCertificate.Subject -match 'Python Software Foundation') "
          "{ 'ok' } else { 'no' }")
    try:
        p = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True,
                           text=True, timeout=60, creationflags=_NO_WINDOW, env={**os.environ, "SMITHY_PY": str(path)})
        return p.stdout.strip() == "ok"
    except Exception:
        return False


def _config(kit: Path) -> str:
    def mapped(host: Path, inside: str, read_only: bool) -> str:
        return (f"<MappedFolder><HostFolder>{escape(str(host))}</HostFolder><SandboxFolder>{inside}</SandboxFolder>"
                f"<ReadOnly>{'true' if read_only else 'false'}</ReadOnly></MappedFolder>")
    return ("<Configuration><Networking>Disable</Networking><vGPU>Disable</vGPU>"
            "<ClipboardRedirection>Disable</ClipboardRedirection><PrinterRedirection>Disable</PrinterRedirection>"
            "<AudioInput>Disable</AudioInput><VideoInput>Disable</VideoInput><MemoryInMB>3072</MemoryInMB>"
            "<MappedFolders>" + mapped(kit / "in", r"C:\Kit\in", True) + mapped(kit / "setup", r"C:\Kit\setup", True)
            + mapped(kit / "out", r"C:\Kit\out", False) + "</MappedFolders></Configuration>")


# Python's own "embeddable" zip (Nov 16, the user: "Yes, go ahead and download"): unzipped in the Sandbox in seconds,
# where the installer took most of each ~11-minute run. The zip itself isn't signed, so only this exact file is used:
# its SHA-256, taken from python.org's file on Nov 16 after all 31 programs in it checked as signed (29 by the Python
# Software Foundation, 2 by Microsoft). Any other copy: the installer, as before.
EMBED_SHA256 = {"python-3.12.10-embed-amd64.zip": "4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3"}


def _sha256(path: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _embed_ok(path: Path) -> bool:
    try:
        return path.is_file() and EMBED_SHA256.get(path.name) == _sha256(path)
    except OSError:
        return False


def _script(installer: str, tests: list[str], per_test_seconds: int, embed: str = "") -> str:
    install = (f"start /wait C:\\Kit\\setup\\{installer} /quiet InstallAllUsers=0 PrependPath=0 Include_test=0 "
               "Include_launcher=0 Include_doc=0 Include_tcltk=0 TargetDir=C:\\Py") if installer else ""
    lines = ["@echo off"]
    if embed:
        # unzipped; its ._pth file decides where Python looks for modules, so C:\Work (the build) is added to it
        lines += [f"powershell -NoProfile -Command \"Expand-Archive -LiteralPath 'C:\\Kit\\setup\\{embed}' "
                  "-DestinationPath 'C:\\Py' -Force; Get-ChildItem 'C:\\Py\\python*._pth' | "
                  "ForEach-Object { Add-Content -LiteralPath $_.FullName ([Environment]::NewLine + 'C:\\Work') }\""]
        if install:                                    # the installer only if the zip didn't give a python.exe
            lines += [f"if not exist C:\\Py\\python.exe ({install})"]
    elif install:
        lines += [install]
    lines += ["if not exist C:\\Py\\python.exe (echo Python didn't install> C:\\Kit\\out\\setup.txt& echo done> "
              "C:\\Kit\\out\\done.txt& exit /b 1)",
              "xcopy C:\\Kit\\in C:\\Work\\ /e /i /q /y >nul",
              "cd /d C:\\Work"]
    for t in tests:
        name = Path(t).stem
        run = f"C:\\Py\\python.exe {t}"
        lines += [f"powershell -NoProfile -Command \"$p = Start-Process -FilePath cmd.exe -ArgumentList '/c {run} > "
                  f"C:\\Kit\\out\\{name}.txt 2>&1' -WorkingDirectory C:\\Work -PassThru -WindowStyle Hidden; "
                  f"if (-not $p.WaitForExit({per_test_seconds * 1000})) {{ Stop-Process -Id $p.Id -Force; "
                  f"Add-Content C:\\Kit\\out\\codes.txt '{t} timeout' }} else {{ Add-Content C:\\Kit\\out\\codes.txt "
                  f"('{t} ' + $p.ExitCode) }}\""]
    lines.append("echo done> C:\\Kit\\out\\done.txt")
    return "\r\n".join(lines) + "\r\n"


def run_tests(job_id: int, folder: Path, rels: list[str], cfg: dict, results_dir: Path, should_stop=None,
              round_no: int = 1) -> dict:
    """{"status": "off"|"busy"|"unavailable"|"passed"|"failed"|"timeout", "tests": {name: "passed"|"failed"|
    "timeout"|"not run"}, "output": {name: last lines}, "why": plain words}."""
    tests = [r for r in rels if is_test(r)]
    if not cfg.get("sandbox_tests"):
        return {"status": "off", "tests": {}, "output": {}, "why": "Sandbox test runs are off (sandbox_tests)"}
    if not tests:
        return {"status": "off", "tests": {}, "output": {}, "why": "the build has no test files"}
    # a Sandbox is a whole virtual machine: never started while a call is on (calls come first, Nov 21)
    worker_shared.wait_while_call("the Sandbox test run", note=log.info, should_stop=should_stop)
    started_file = results_dir / "sandbox-runs" / "started.json"
    if running():
        _stop_leftovers(started_file)
    if running():
        return {"status": "busy", "tests": {t: "not run" for t in tests}, "output": {},
                "why": "another Windows Sandbox is running (only one at a time)"}
    installer = Path(cfg.get("sandbox_python") or Path.home() / "Downloads" / "python-3.12.10-amd64.exe")
    embed = Path(cfg.get("sandbox_python_zip") or Path.home() / "Downloads" / "python-3.12.10-embed-amd64.zip")
    embed_ok = _embed_ok(embed)
    installer_ok = installer.is_file() and _signed_by_python(installer)
    if not embed_ok and not installer_ok:
        return {"status": "unavailable", "tests": {t: "not run" for t in tests}, "output": {},
                "why": f"the Python installer ({installer.name}) isn't there or isn't signed by the {PYTHON_SIGNER}"}
    kit = results_dir / "sandbox-runs" / f"{job_id:05d}-{round_no}"
    if kit.exists():
        shutil.rmtree(kit, ignore_errors=True)
    for d in ("in", "setup", "out"):
        (kit / d).mkdir(parents=True)
    for r in rels:                                         # the build's own files only
        target = kit / "in" / r
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(folder / r, target)
    if embed_ok:
        shutil.copyfile(embed, kit / "setup" / embed.name)
    if installer_ok:                                       # also the fallback when the zip is used
        shutil.copyfile(installer, kit / "setup" / installer.name)
    per_test = int(cfg.get("sandbox_test_seconds", 120))
    (kit / "setup" / "run.cmd").write_text(_script(installer.name if installer_ok else "", tests, per_test,
                                                   embed.name if embed_ok else ""), encoding="ascii")
    limit = time.monotonic() + 60 * float(cfg.get("sandbox_minutes", 15))
    sid, viewer = "", None
    try:
        steps.info("Running the tests%s in a throwaway Windows Sandbox (networking off): %s.", about(), ", ".join(tests))
        code, out = _wsb("start", "--config", _config(kit), "--raw", timeout=180)
        m = re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", out, re.I)
        if code != 0 or not m:
            return {"status": "unavailable", "tests": {t: "not run" for t in tests}, "output": {},
                    "why": "Windows Sandbox didn't start: " + out.strip()[:200]}
        sid = m.group(0)
        _remember(started_file, sid, add=True)
        viewer = subprocess.Popen(["wsb", "connect", "--id", sid], creationflags=_NO_WINDOW)   # a signed-in session
        if minimize_wanted(cfg):                           # its window off the person's screen (Nov 22, the user)
            threading.Thread(target=_minimize_sandbox_windows, daemon=True, name="sandbox-minimize").start()
        started, runner = False, None
        while time.monotonic() < limit and not started:
            if should_stop:
                should_stop(0)
            # left running (never cut off: that could stop the tests inside); retried only when it fails at
            # once, which it does until the signed-in session is ready (0x80070520)
            runner = subprocess.Popen(["wsb", "exec", "--id", sid, "-r", "ExistingLogin", "-c", r"C:\Kit\setup\run.cmd"],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW)
            try:
                started = runner.wait(timeout=20) == 0
            except subprocess.TimeoutExpired:
                started = True                             # still going: the script is running
            if not started:
                time.sleep(5)
        while time.monotonic() < limit and not (kit / "out" / "done.txt").exists():
            if should_stop:
                should_stop(0)
            time.sleep(3)
        timed_out = not (kit / "out" / "done.txt").exists()
    finally:
        if sid:
            _wsb("stop", "--id", sid, timeout=120)
            _remember(started_file, sid, add=False)
        if viewer is not None:
            try:
                viewer.kill()
            except Exception:
                pass
        shutil.rmtree(kit / "setup", ignore_errors=True)    # the copied installer goes
    codes = {}
    codes_file = kit / "out" / "codes.txt"
    if codes_file.exists():
        for line in codes_file.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.strip().rsplit(" ", 1)
            if len(parts) == 2:
                codes[parts[0]] = "timeout" if parts[1] == "timeout" else "passed" if parts[1] == "0" else "failed"
    result = {t: codes.get(t, "timeout" if timed_out else "not run") for t in tests}
    output, full = {}, {}                  # full: the whole output, so a fix can find every file a failure names
    for t in tests:                        # (task 55: the traceback naming academy_readme.py was above the last 25)
        f = kit / "out" / f"{Path(t).stem}.txt"
        if f.exists():
            full[t] = f.read_text(encoding="utf-8", errors="replace")
            output[t] = "\n".join(full[t].splitlines()[-60:])
    if (kit / "out" / "setup.txt").exists():
        return {"status": "unavailable", "tests": result, "output": output, "full": full,
                "why": "Python didn't install in the Sandbox"}
    status = ("timeout" if timed_out or "timeout" in result.values() else
              "passed" if all(v == "passed" for v in result.values()) else "failed")
    skipped = {t: n for t in tests if (n := skipped_count(full.get(t, "")))}
    log.info("build %d: Sandbox tests %s: %s%s", job_id, status, result, f", skipped {skipped}" if skipped else "")
    steps.info("Sandbox test run: %s.", ", ".join(f"{t} {v}" + (f" ({skipped[t]} skipped)" if t in skipped else "")
                                                 for t, v in result.items()))
    return {"status": status, "tests": result, "output": output, "full": full, "why": "", "skipped": skipped}


def skipped_count(out: str) -> int:
    """How many tests a run skipped: unittest's "OK (skipped=37)" / "FAILED (failures=1, skipped=2)", or pytest's
    "3 skipped". A skipped test checks nothing (Nov 19, task 61: 37 of 47 skipped and the run read as passed)."""
    m = re.search(r"\bskipped=(\d+)\)", out) or re.search(r"\b(\d+) skipped\b", out)
    return int(m.group(1)) if m else 0
