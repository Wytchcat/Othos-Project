#!/usr/bin/env bash
# The checks that must pass before a pull request. Run from anywhere: bash scripts/check.sh
# Works from a fresh clone on Ubuntu (cloud sessions, CI). Same file in every Othos-family repo; what differs is scripts/check.conf.
# It installs what is missing into ~/.cache/othos-check (change with OTHOS_CHECK_CACHE) and runs everything on a
# throwaway copy, so it never writes into a .venv, settings file, build or queue of this folder. The only thing it may
# add here is test-logs/ lines when a test fails or needs a re-run (the project's re-run rules; commit them).
# No services are needed: no check talks to Ollama, LiveKit or a model.
# Other repos it needs (SIBLINGS in check.conf, as Name:VARIABLE) are taken from, in order: that variable, a folder
# of that name beside this one, or a clone it makes in the cache.
set -uo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
CACHE=${OTHOS_CHECK_CACHE:-$HOME/.cache/othos-check}
SIBLINGS=""; REQUIREMENTS=""; PACKAGES=""; UI_DIR=""; TESTS=0; PINNED=""; EXTRA=""
# shellcheck source=/dev/null
. "$ROOT/scripts/check.conf"

mkdir -p "$CACHE"
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
FAILED=()
START=$SECONDS
export PYTHONIOENCODING=utf-8 PYTHONDONTWRITEBYTECODE=1

die() { echo; echo "FAILED:"; echo " - setup: $1"; exit 1; }

step() {   # step "name" command...   quiet when it passes, the end of its output when it fails
    local name=$1 t=$SECONDS; shift
    if "$@" >"$WORK/step.log" 2>&1; then
        echo "ok    $name ($((SECONDS - t))s)"
    else
        echo "FAIL  $name ($((SECONDS - t))s)"; tail -n 25 "$WORK/step.log" | sed 's/^/      /'
        FAILED+=("$name")
    fi
}

repo_dir() {   # where another Othos repo is: variable, sibling folder, or a clone in the cache
    local name=$1 var=$2 d url
    if [ -n "${!var:-}" ]; then echo "${!var}"; return; fi
    for d in "$ROOT"/../*; do
        if [ -d "$d/.git" ] && [ "$(basename "$d" | tr '[:upper:]' '[:lower:]')" = "$(echo "$name" | tr '[:upper:]' '[:lower:]')" ]; then
            echo "$d"; return
        fi
    done
    d="$CACHE/repos/$name"
    url=$(git -C "$ROOT" remote get-url origin 2>/dev/null) || return 1
    if [ -d "$d/.git" ]; then
        { git -C "$d" fetch -q origin main && git -C "$d" reset -q --hard FETCH_HEAD; } >&2 || return 1
    else
        GIT_TERMINAL_PROMPT=0 git clone -q "${url%/*}/$name.git" "$d" >&2 || return 1
    fi
    echo "$d"
}

copy_files() {   # copy_files from to [leave-out regex]   tracked and new files only; ignored files (keys, settings) stay
    local from=$1 to=$2 skip=${3:-'^$'}
    mkdir -p "$to"
    (cd "$from" && git ls-files -z --cached --others --exclude-standard | grep -zvE "$skip" |
        while IFS= read -r -d '' f; do [ -e "$f" ] && [ ! -e "$to/$f" ] && printf '%s\0' "$f"; done |
        tar --null -T - -cf -) | tar -xf - -C "$to"
}

# --- the throwaway copy: this repo first, then the files the other repos hold (the layout on the PC) ---
RUN="$WORK/run"
copy_files "$ROOT" "$RUN" || die "could not copy this repo"
PRIVATE=""
for entry in $SIBLINGS; do
    s=${entry%%:*}; var=${entry##*:}
    d=$(repo_dir "$s" "$var") || die "needs the $s repo: clone it beside this folder or set $var"
    echo "using $s at $(git -C "$d" rev-parse --abbrev-ref HEAD)@$(git -C "$d" rev-parse --short HEAD)  ($d)"
    [ "$var" = OTHOS_PRIVATE_DIR ] && PRIVATE=$d
    copy_files "$d" "$RUN" '^(\.claude|\.github|tests|test-logs|handoffs|bugfixes|docs|Othos_future|Othos-ui)/' || die "could not copy $s"
done
(cd "$RUN" && git init -q && git add -A) >/dev/null 2>&1

# --- Python, and packages only when the list of them changed ---
PY=""
if [ -n "$REQUIREMENTS$PACKAGES" ] || [ "$TESTS" = 1 ] || [ -n "$PINNED" ]; then
    for c in python3.12 "py -3.12" python3 python; do
        if $c -c 'import sys; sys.exit(sys.version_info[:2] != (3, 12))' 2>/dev/null; then BASE=$c; break; fi
    done
    [ -n "${BASE:-}" ] || die "Python 3.12 is not installed (Ubuntu: sudo apt-get install python3.12 python3.12-venv)"
    PIP_ARGS=()
    if [ -n "$REQUIREMENTS" ]; then PIP_ARGS=(-r "$RUN/$REQUIREMENTS"); KEY=$(cat "$RUN/$REQUIREMENTS" | cksum)
    else
        read -r -a PIP_ARGS <<<"$PACKAGES"
        [ -n "$PRIVATE" ] && PIP_ARGS+=(-c "$PRIVATE/requirements.txt")
        KEY=$( { echo "$PACKAGES"; [ -n "$PRIVATE" ] && cat "$PRIVATE/requirements.txt"; } | cksum)
    fi
    VENV="$CACHE/venv-${KEY%% *}"
    PY="$VENV/bin/python"; [ -x "$VENV/Scripts/python.exe" ] && PY="$VENV/Scripts/python.exe"
    if [ ! -f "$VENV/.done" ]; then
        echo "installing Python packages (first run, or the list changed)..."
        rm -rf "$VENV"
        if ! $BASE -m venv "$VENV" >"$WORK/venv.log" 2>&1; then
            command -v apt-get >/dev/null && { sudo -n true 2>/dev/null && SUDO=sudo || SUDO=""
                $SUDO apt-get install -y -qq python3.12-venv >/dev/null 2>&1; rm -rf "$VENV"; }
            $BASE -m venv "$VENV" || die "could not make a Python environment"
        fi
        PY="$VENV/bin/python"; [ -x "$VENV/Scripts/python.exe" ] && PY="$VENV/Scripts/python.exe"
        if [ ${#PIP_ARGS[@]} -gt 0 ]; then
            "$PY" -m pip install -q --disable-pip-version-check "${PIP_ARGS[@]}" >"$WORK/pip.log" 2>&1 ||
                { tail -n 15 "$WORK/pip.log"; die "pip install failed"; }
        fi
        touch "$VENV/.done"
    fi
fi

# --- the checks ---
if [ -n "$PY" ]; then
    compile_all() {
        (cd "$ROOT" && git ls-files -z --cached --others --exclude-standard -- '*.py' ':!Othos_future' ':!.claude' |
            xargs -0 -r "$PY" -c 'import sys, warnings
warnings.simplefilter("ignore")
bad = 0
for f in sys.argv[1:]:
    try:
        compile(open(f, "rb").read(), f, "exec")
    except (SyntaxError, ValueError) as e:
        print(f"{f}: {e}"); bad = 1
sys.exit(bad)')
    }
    step "Python files compile" compile_all
fi
if [ -n "$PINNED" ]; then
    pinned() { ! grep -vE '^[[:space:]]*(#.*)?$|^[A-Za-z0-9._-]+(\[[A-Za-z0-9,_-]+\])?==[^[:space:]]+[[:space:]]*$' "$ROOT/$PINNED"; }
    step "every line of $PINNED is name==version" pinned
fi
for e in $EXTRA; do
    extra() { (cd "$RUN" && PYTHONPATH="$RUN" timeout 120 "$PY" "$e"); }
    step "$e" extra
done

if [ -n "$UI_DIR" ]; then
    UI="$CACHE/ui/$NAME"
    mkdir -p "$UI"
    # fresh source each time; node_modules and the build cache stay
    find "$UI" -mindepth 1 -maxdepth 1 ! -name node_modules ! -name .next -exec rm -rf {} +
    copy_files "$ROOT/$UI_DIR" "$UI"
    export CI=true NEXT_TELEMETRY_DISABLED=1
    command -v node >/dev/null || die "Node is not installed (the call page checks need it)"
    if command -v pnpm >/dev/null; then PNPM=(pnpm)
    else PNPM=(npx -y "$(node -p "require('$UI/package.json').packageManager" 2>/dev/null || echo pnpm@9.15.9)"); fi
    ui() { (cd "$UI" && timeout 120 "${PNPM[@]}" "$@"); }
    step "call page: install" ui install --frozen-lockfile
    step "call page: lint" ui lint
    step "call page: format" ui format:check
    step "call page: build" ui build
fi

: >"$WORK/failed-tests"
if [ "$TESTS" = 1 ]; then
    echo "running the tests..."
    t=$SECONDS
    LABEL=$(git -C "$ROOT" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)
    if "$PY" "$ROOT/scripts/check_tests.py" "$RUN" "$ROOT" "$LABEL" "$WORK/failed-tests"; then
        echo "ok    tests ($((SECONDS - t))s)"
    else
        echo "FAIL  tests ($((SECONDS - t))s)"
        if [ -s "$WORK/failed-tests" ]; then
            while IFS= read -r n; do FAILED+=("tests/$n.py"); done <"$WORK/failed-tests"
        else FAILED+=("tests (the runner stopped)"); fi
    fi
fi

echo
echo "Took $((SECONDS - START))s."
if [ ${#FAILED[@]} -gt 0 ]; then
    echo "FAILED:"; printf ' - %s\n' "${FAILED[@]}"; exit 1
fi
echo "All checks passed."
