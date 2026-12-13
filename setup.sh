#!/usr/bin/env bash
# BizBot Studio installer for macOS and Linux.
# Checks what's needed, ASKS before installing anything, and never breaks an existing setup:
# everything goes into a private virtual environment in ./.venv.
#   bash setup.sh            interactive
#   bash setup.sh --yes      approve installs in advance (for servers/CI)
set -uo pipefail
cd "$(dirname "$0")"
YES=0; [ "${1:-}" = "--yes" ] && YES=1

say()  { printf '\033[1;36m▸\033[0m %s\n' "$*"; }
ok()   { printf '\033[1;32m✓\033[0m %s\n' "$*"; }
fail() { printf '\n\033[1;31m✗ %s\033[0m\n  %s\n\n' "$1" "$2"; exit 1; }
ask()  { [ $YES -eq 1 ] && return 0; read -r -p "  $1 [y/N] " a; [[ "$a" =~ ^[Yy]$ ]]; }

find_python() {
  for c in python3.13 python3.12 python3.11 python3; do
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
      echo "$c"; return 0; fi
  done
  return 1
}

install_python() {
  say "Python 3.11 or newer is needed and wasn't found."
  if   command -v brew    >/dev/null; then cmd="brew install python@3.13"
  elif command -v apt-get >/dev/null; then cmd="sudo apt-get update && sudo apt-get install -y python3 python3-venv python3-pip"
  elif command -v dnf     >/dev/null; then cmd="sudo dnf install -y python3 python3-pip"
  elif command -v pacman  >/dev/null; then cmd="sudo pacman -S --noconfirm python python-pip"
  else fail "No supported package manager found." "Install Python 3.11+ from https://www.python.org/downloads/ and run this again."; fi
  echo "  This will run:  $cmd"
  ask "Install Python now?" || fail "Python wasn't installed." "Install Python 3.11+ yourself, then run: bash setup.sh"
  bash -c "$cmd" || fail "Installing Python failed." "Nothing else was changed. Try installing Python 3.11+ manually."
}

say "Checking Python…"
PY=$(find_python) || { install_python; PY=$(find_python) || fail "Python is still not available." "Open a new terminal and run this again."; }
ok "Using $($PY --version)"

if [ ! -d .venv ]; then
  say "Creating a private environment in .venv (your system Python is not touched)…"
  $PY -m venv .venv 2>/dev/null || {
    command -v apt-get >/dev/null && ask "The 'venv' module is missing. Install python3-venv with apt?" && sudo apt-get install -y python3-venv && $PY -m venv .venv
  } || fail "Couldn't create the environment." "Install your distribution's python3-venv package and run this again."
fi
ok "Environment ready"

say "Installing BizBot's packages…"
.venv/bin/python -m pip install --disable-pip-version-check -q --upgrade pip >/dev/null 2>&1
.venv/bin/python -m pip install --disable-pip-version-check -q -r requirements.txt \
  || fail "Some packages didn't install." "Check your internet connection and run this again; nothing that worked before was removed."
ok "Packages installed"

if [ ! -f .env ]; then
  say "Creating .env with fresh secrets…"
  rnd() { .venv/bin/python -c 'import secrets;print(secrets.token_urlsafe(24))'; }
  printf 'BIZBOT_SECRET=%s\nBIZBOT_ADMIN_TOKEN=%s\nBIZBOT_PLATFORM_TOKEN=%s\n' "$(rnd)" "$(rnd)" "$(rnd)" > .env
  chmod 600 .env
fi
ok "Settings in .env (keep this file private)"

.venv/bin/python - <<'PY'
from bizbot import doctor
for f in doctor.report()["features"]:
    print(("  ✓ " if f["ok"] else "  · ") + f["label"] + ("" if f["ok"] else "  (off; install later from Admin → System health)"))
PY

echo
ok "All set. Start BizBot with:"
echo "    set -a; . ./.env; set +a; .venv/bin/uvicorn bizbot.app:app --port 8000"
echo "  then open http://localhost:8000  (your admin token is in .env)"
