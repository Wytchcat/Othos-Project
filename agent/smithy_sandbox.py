"""The Smithy: a build's tests, run in a throwaway Windows Sandbox.

The Smithy never runs anything on this PC. With `sandbox_tests: true` in smithy.json (off by default), a
build's test files may run inside Windows Sandbox:
- networking OFF, no clipboard, printer, microphone or camera; the Sandbox is thrown away afterwards
- only three folders are mapped: the build's files (read-only), Python (read-only, copied from Downloads only
  after it checks: the installer signed by the Python Software Foundation, the embeddable zip by its pinned
  SHA-256) and one output folder
- Python 3.12.10 is unzipped inside (or installed, when the zip isn't there or doesn't work), the build is copied
  to C:\\Work there, each test runs with a time limit, and only its output and exit code come back
- a build with JavaScript tests also gets Node: the installer from Downloads, signed by the OpenJS Foundation,
  installed inside; each such test runs with node
- one Sandbox at a time: if one is already running (an installer test), the tests aren't run, and it says so
- the tests run as the Sandbox's system account, so no signed-in session and no window is ever opened (a window
  would flash on the user's screen; problem 30)

Nothing from the Sandbox is applied, and the copied installer is deleted afterwards (the user's rule for kits).
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import time
from contextvars import ContextVar
from pathlib import Path
from xml.sax.saxutils import escape

import smithy_langs
import worker_shared

log = logging.getLogger("worker")
steps = logging.getLogger("worker.step")
_NO_WINDOW = 0x08000000
PYTHON_SIGNER = "Python Software Foundation"
NODE_SIGNER = "OpenJS Foundation"
# what the build is about, in plain words ("academy lessons"), set by smithy_jobs once the plan is known, so a step
# line says what is being done for what (voice reads the latest step aloud)
ABOUT: ContextVar[str] = ContextVar("smithy_about", default="")


def about() -> str:
    """" for the academy lessons" (or "" when not known), to put after a step's verb."""
    return f" for the {ABOUT.get()}" if ABOUT.get() else ""


def is_test(rel: str) -> bool:
    """A Python test file (the rule is smithy_langs'; any language: smithy_langs.is_test)."""
    return smithy_langs.PYTHON.is_test(rel)


def is_js_test(rel: str) -> bool:
    """A JavaScript test file: test_x.js, test-x.mjs, x_test.js, x.test.js (or .mjs / .cjs). The rule is smithy_langs'
    (task 114)."""
    return smithy_langs.JAVASCRIPT.is_test(rel)


def _out_name(test: str) -> str:
    """The name of a test's output file: a Python test's stem, as before; another test's whole name."""
    return Path(test).stem if test.lower().endswith(".py") else Path(test).name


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
    """Stop the Sandboxes an earlier run of The Smithy started and never stopped (one closed mid-test keeps running,
    and the next run's tests would be skipped as "another Sandbox is running"). Only ones it recorded, from another
    run; one this run is using, or any Sandbox it didn't start, is left alone."""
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


def _signed_by(path: Path, signer: str = PYTHON_SIGNER) -> bool:
    """Is the file's Authenticode signature valid, and its signer's name `signer`?"""
    ps = ("$s = Get-AuthenticodeSignature -LiteralPath $env:SMITHY_PY; "
          "if ($s.Status -eq 'Valid' -and $s.SignerCertificate.Subject -match ('^CN=' + [regex]::Escape($env:SMITHY_SIGNER)"
          " + ',')) { 'ok' } else { 'no' }")
    try:
        p = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True,
                           text=True, timeout=60, creationflags=_NO_WINDOW,
                           env={**os.environ, "SMITHY_PY": str(path), "SMITHY_SIGNER": signer})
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


# Python's own "embeddable" zip: unzipped in the Sandbox in seconds, where the installer took most of each run. The
# zip itself isn't signed, so only this exact file is used: its SHA-256, taken from python.org's file after all 31
# programs in it checked as signed (29 by the Python Software Foundation, 2 by Microsoft). Any other copy: the installer.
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


def _script(installer: str, tests: list[str], per_test_seconds: int, embed: str = "", node: str = "",
            made: dict[str, str] | None = None) -> str:
    """`node`: the Node installer's name, installed to C:\\Node for the JavaScript tests. `made`: {generated file: its
    generator} (C2): each generator runs first, like a test; one that fails ends the run (the tests aren't run), and
    each file it made is copied out as gen-N.out."""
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
              "C:\\Kit\\out\\done.txt& exit /b 1)"]
    if node:
        lines += [f"start /wait msiexec /i C:\\Kit\\setup\\{node} /qn INSTALLDIR=C:\\Node\\",
                  "if not exist C:\\Node\\node.exe (echo Node didn't install> C:\\Kit\\out\\setup.txt& echo done> "
                  "C:\\Kit\\out\\done.txt& exit /b 1)"]
    lines += ["xcopy C:\\Kit\\in C:\\Work\\ /e /i /q /y >nul",
              "cd /d C:\\Work"]
    made = made or {}
    for t in [*dict.fromkeys(made.values()), *tests]:
        name = _out_name(t)
        run = (smithy_langs.lang_of(t) or smithy_langs.JAVASCRIPT).run.format(test=t)   # its language's command
        lines += [f"powershell -NoProfile -Command \"$p = Start-Process -FilePath cmd.exe -ArgumentList '/c {run} > "
                  f"C:\\Kit\\out\\{name}.txt 2>&1' -WorkingDirectory C:\\Work -PassThru -WindowStyle Hidden; "
                  f"if (-not $p.WaitForExit({per_test_seconds * 1000})) {{ Stop-Process -Id $p.Id -Force; "
                  f"Add-Content C:\\Kit\\out\\codes.txt '{t} timeout' }} else {{ Add-Content C:\\Kit\\out\\codes.txt "
                  f"('{t} ' + $p.ExitCode) }}\""]
        if t in made.values():
            lines += [f"findstr /b /c:\"{t} 0\" C:\\Kit\\out\\codes.txt >nul || goto finish"]
            lines += [f"copy /y \"C:\\Work\\{out.replace('/', chr(92))}\" C:\\Kit\\out\\gen-{i}.out >nul"
                      for i, (out, gen) in enumerate(made.items()) if gen == t]
    lines += [":finish", "echo done> C:\\Kit\\out\\done.txt"]
    return "\r\n".join(lines) + "\r\n"


def run_tests(job_id: int, folder: Path, rels: list[str], cfg: dict, results_dir: Path, should_stop=None,
              round_no: int = 1, generated: dict[str, str] | None = None) -> dict:
    """{"status": "off"|"busy"|"unavailable"|"passed"|"failed"|"timeout", "tests": {name: "passed"|"failed"|
    "timeout"|"not run"}, "output": {name: last lines}, "why": plain words}. `generated` ({file: its generator}, C2):
    each generator runs first, as a test of that name; the files it makes are put in `folder`, never written by a model."""
    generated = generated or {}
    tests = [r for r in rels if smithy_langs.is_test(r)]
    if not cfg.get("sandbox_tests"):
        return {"status": "off", "tests": {}, "output": {}, "why": "Sandbox test runs are off (sandbox_tests)"}
    if not tests:
        return {"status": "off", "tests": {}, "output": {}, "why": "the build has no test files"}
    # a Sandbox is a whole virtual machine: never started while a call is on (calls come first)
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
    installer_ok = installer.is_file() and _signed_by(installer)
    if not embed_ok and not installer_ok:
        return {"status": "unavailable", "tests": {t: "not run" for t in tests}, "output": {},
                "why": f"the Python installer ({installer.name}) isn't there or isn't signed by the {PYTHON_SIGNER}"}
    node = Path(cfg.get("sandbox_node") or Path.home() / "Downloads" / "node-v26.13.0-x64.msi")
    uses_node = bool(generated) or any(map(is_js_test, tests))
    if uses_node and not (node.is_file() and _signed_by(node, NODE_SIGNER)):
        return {"status": "unavailable", "tests": {t: "not run" for t in tests}, "output": {},
                "why": f"the Node installer ({node.name}) isn't there or isn't signed by the {NODE_SIGNER}"}
    node_name = node.name if uses_node else ""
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
    if node_name:
        shutil.copyfile(node, kit / "setup" / node_name)
    per_test = int(cfg.get("sandbox_test_seconds", 120))
    (kit / "setup" / "run.cmd").write_text(_script(installer.name if installer_ok else "", tests, per_test,
                                                   embed.name if embed_ok else "", node_name, generated), encoding="ascii")
    limit = time.monotonic() + 60 * float(cfg.get("sandbox_minutes", 15))
    sid = ""
    try:
        steps.info("Running the tests%s in a throwaway Windows Sandbox (networking off): %s.", about(), ", ".join(tests))
        code, out = _wsb("start", "--config", _config(kit), "--raw", timeout=180)
        m = re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", out, re.I)
        if code != 0 or not m:
            return {"status": "unavailable", "tests": {t: "not run" for t in tests}, "output": {},
                    "why": "Windows Sandbox didn't start: " + out.strip()[:200]}
        sid = m.group(0)
        _remember(started_file, sid, add=True)
        started, runner = False, None
        while time.monotonic() < limit and not started:
            if should_stop:
                should_stop(0)
            # as the system account: no `wsb connect`, so no window. Left running (never cut off: that could
            # stop the tests inside); retried only when it fails at once, as it may while the Sandbox is still starting
            runner = subprocess.Popen(["wsb", "exec", "--id", sid, "-r", "System", "-c", r"C:\Kit\setup\run.cmd"],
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
        shutil.rmtree(kit / "setup", ignore_errors=True)    # the copied installer goes
    codes = {}
    codes_file = kit / "out" / "codes.txt"
    if codes_file.exists():
        for line in codes_file.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.strip().rsplit(" ", 1)
            if len(parts) == 2:
                codes[parts[0]] = "timeout" if parts[1] == "timeout" else "passed" if parts[1] == "0" else "failed"
    todo = [*dict.fromkeys(generated.values()), *tests]          # a generator is run, reported and fixed like a test
    result = {t: codes.get(t, "timeout" if timed_out else "not run") for t in todo}
    for i, out in enumerate(generated):                          # the files the generators made, into the draft
        made = kit / "out" / f"gen-{i}.out"
        if made.is_file() and result.get(generated[out]) == "passed":
            (folder / out).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(made, folder / out)
    output, full = {}, {}                  # full: the whole output, so a fix can find every file a failure names
    for t in todo:                         # (a traceback's file can be above the last 25 lines; task 55)
        f = kit / "out" / f"{_out_name(t)}.txt"
        if f.exists():
            full[t] = f.read_text(encoding="utf-8", errors="replace")
            output[t] = "\n".join(full[t].splitlines()[-60:])
    setup = kit / "out" / "setup.txt"
    if setup.exists():
        said = setup.read_text(encoding="ascii", errors="replace").strip() or "Python didn't install"
        return {"status": "unavailable", "tests": result, "output": output, "full": full,
                "why": f"{said} in the Sandbox"}
    status = ("timeout" if timed_out or "timeout" in result.values() else
              "passed" if all(v == "passed" for v in result.values()) else "failed")
    skipped = {t: n for t in tests if (n := skipped_count(full.get(t, "")))}
    log.info("build %d: Sandbox tests %s: %s%s", job_id, status, result, f", skipped {skipped}" if skipped else "")
    steps.info("Sandbox test run: %s.", ", ".join(f"{t} {v}" + (f" ({skipped[t]} skipped)" if t in skipped else "")
                                                 for t, v in result.items()))
    return {"status": status, "tests": result, "output": output, "full": full, "why": "", "skipped": skipped}


def skipped_count(out: str) -> int:
    """How many tests a run skipped: unittest's "OK (skipped=37)" / "FAILED (failures=1, skipped=2)", or pytest's
    "3 skipped", or node:test's summary lines "ℹ skipped 2" and "ℹ todo 1" ("# skipped 2" in TAP). A skipped test
    checks nothing, so a run with skips can't read as passed (task 61)."""
    m = re.search(r"\bskipped=(\d+)\)", out) or re.search(r"\b(\d+) skipped\b", out)
    if m:
        return int(m.group(1))
    # "ℹ" is a letter to \w, and a console may print it as 2-3 other characters: any non-ASCII mark, or "#"
    return sum(int(n) for n in re.findall(r"(?m)^(?:#|[^\x00-\x7f]{1,3})?[ \t]*(?:skipped|todo)[ \t]+(\d+)[ \t]*$", out))
