#!/usr/bin/env bash
# ModaFleet setup: system tools, a Python virtual environment with Flask, and a check for sima-cli.
# Safe to run again at any time.
set -euo pipefail
cd "$(dirname "$0")"

say()  { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
ok()   { printf '\033[1;32m  ✓\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m  !\033[0m %s\n' "$*"; }

say "System tools (nmap for the network scan, sshpass + ssh to log in to the boards)"
missing=()
for t in nmap sshpass ssh python3 curl; do command -v "$t" >/dev/null || missing+=("$t"); done
python3 -c 'import venv, ensurepip' 2>/dev/null || missing+=(python3-venv)
if ((${#missing[@]})); then
  pkgs=()
  for t in "${missing[@]}"; do [ "$t" = ssh ] && pkgs+=(openssh-client) || pkgs+=("$t"); done
  if command -v apt-get >/dev/null; then
    say "Installing: ${pkgs[*]} (needs sudo)"
    sudo apt-get update -qq && sudo apt-get install -y "${pkgs[@]}"
  else
    warn "Please install: ${pkgs[*]}"; exit 1
  fi
fi
ok "nmap, sshpass, ssh"

say "Python virtual environment (.venv) with Flask for the web dashboard"
[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt
ok "$(.venv/bin/python -c 'import flask; print("Flask", flask.__version__)')"

say "sima-cli (does the actual NetBoot + flash; installed if missing)"
sima=""
for c in "$(command -v sima-cli || true)" "$HOME/.sima-cli/.venv/bin/sima-cli"; do
  [ -n "$c" ] && [ -x "$c" ] && { sima="$c"; break; }
done
if [ -n "$sima" ]; then
  ok "found $sima"
else
  say "sima-cli is not installed - installing it with SiMa.ai's installer"
  curl -fsSL https://artifacts.neat.sima.ai/sima-cli/linux-mac.sh | bash
  if [ -x "$HOME/.sima-cli/.venv/bin/sima-cli" ] || command -v sima-cli >/dev/null; then
    ok "sima-cli installed"
  else
    warn "sima-cli did not install. Try again: curl -fsSL https://artifacts.neat.sima.ai/sima-cli/linux-mac.sh | bash"
    exit 1
  fi
fi

chmod +x run.sh modalix_batch_upgrade.py demo.py 2>/dev/null || true
echo
say "Done. Start ModaFleet with:"
echo "    ./run.sh                 # terminal dashboard + web dashboard on http://localhost:8080"
echo "    ./run.sh --demo          # try it first with simulated boards (no hardware, no root)"
