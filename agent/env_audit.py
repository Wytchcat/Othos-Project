"""Which secret-looking settings still sit in plain text in .env (env_audit.py).

A key in .env is text anyone who can read the folder, a copy of it or a backup of it can read. Keys saved in the
Providers window are encrypted (worker_keys.py). This only looks: it returns NAMES, never a value, and changes nothing.
Run: .venv\\Scripts\\python.exe env_audit.py   (prints the names it finds)
"""
from __future__ import annotations

import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
# a setting is secret-looking when one word of its name is one of these (RAVELRY_KEY, GOOGLE_CLIENT_SECRET, OWNER_PIN);
# words are split at "_" so a name that merely contains them (KEYBOARD_LAYOUT, SPINNER) doesn't count
_SECRET_WORDS = {"KEY", "KEYS", "TOKEN", "TOKENS", "SECRET", "SECRETS", "PASSWORD", "PASSWD", "PASS", "PWD", "PIN",
                 "CREDENTIAL", "CREDENTIALS"}
_PLACEHOLDER = re.compile(r"^(?:your[-_ ]?.*|<.*>|x+|changeme|todo|none|null|example.*)$", re.I)


def looks_secret(name: str) -> bool:
    return any(w in _SECRET_WORDS for w in name.upper().split("_"))


def secret_names(path: Path | str | None = None) -> list[str]:
    """Names in the .env file that look secret and have a value that isn't empty or an obvious placeholder."""
    p = Path(path) if path else HERE / ".env"
    try:
        from dotenv import dotenv_values
        values = dotenv_values(p)
    except Exception:
        return []                      # no file, or it can't be read: nothing to say
    return sorted(k for k, v in values.items()
                  if k and looks_secret(k) and v and v.strip() and not _PLACEHOLDER.match(v.strip()))


def warning(path: Path | str | None = None) -> str:
    """One sentence for the log, or "" when .env holds no secret-looking setting. Names only."""
    names = secret_names(path)
    if not names:
        return ""
    return (f"{len(names)} secret-looking setting(s) are in plain text in .env: {', '.join(names)}. "
            "Anyone who can read this folder or a copy of it can read them; a key saved in the Providers window is "
            "encrypted instead. If one has been in a shared or copied folder, make a new one at its provider.")


if __name__ == "__main__":
    print(warning() or "no secret-looking setting in .env")
