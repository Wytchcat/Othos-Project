"""Small helpers more than one Othos file needs, kept in one place so a rule has one copy.

    write_atomic(path, text)   a whole file or nothing (side file, then swapped in)
    load_env()                 .env next to this file into this process's environment (values never shown)
    sentences(text)            a turn split into sentences: curly apostrophes made plain, split after . ! ? or …

ownerpin.py keeps its own writer: the installer runs it alone, before the rest of the code is in place.
"""
import os
import re
import secrets
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")


def write_atomic(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Write a whole file or nothing: a side file, then swapped in. A crash part-way leaves the old file, never a
    broken one (a broken held.json reads as empty, which would bring back a name the user retired)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        tmp.write_text(text, encoding=encoding)
        for attempt in range(30):          # Windows: os.replace fails while another process has the file open
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 29:
                    raise
                time.sleep(0.05)
    finally:
        tmp.unlink(missing_ok=True)


def load_env(path: Path | str | None = None) -> None:
    """Put the settings into the environment of this process (values are never shown): .env first, then the keys saved
    with Windows' protection (worker_keys.py, %LOCALAPPDATA%\\Othos\\keys.dat), which win over the same name in .env,
    the rule the workers already use. A key that moved out of .env into the store is found here. A store that is
    missing, damaged or another account's leaves .env as it was."""
    try:
        from dotenv import load_dotenv
        load_dotenv(Path(path) if path else HERE / ".env", override=False)
    except ImportError:
        pass
    try:
        import worker_keys
        os.environ.update(worker_keys.saved())
    except Exception:
        pass                                    # no store, or it can't be read: .env alone, as before


def sentences(text: str) -> list[str]:
    """'Remind me… Call Jo’s mum.' -> ['Remind me…', "Call Jo's mum."]. '3.5' stays whole."""
    return [s.strip() for s in _SENTENCE_END.split((text or "").replace("’", "'").strip()) if s.strip()]
