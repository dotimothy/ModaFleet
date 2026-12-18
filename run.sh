#!/usr/bin/env bash
# Start ModaFleet. Every option is passed through (./run.sh --help lists them).
#   ./run.sh                    terminal dashboard + web dashboard (http://localhost:8080)
#   ./run.sh --mode web         web dashboard only (the terminal prints events)
#   ./run.sh --mode cli         terminal dashboard only
#   ./run.sh --demo             simulated boards: try every screen without hardware or root
# ModaFleet asks for your sudo password itself (the network scan and the TFTP server need root).
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -x .venv/bin/python ]; then
  echo "First run ./setup.sh (creates .venv and checks the tools ModaFleet needs)." >&2
  exit 1
fi

args=()
demo=0
has_mode=0
for a in "$@"; do
  case "$a" in
    --demo) demo=1 ;;
    --mode|--mode=*|--headless) has_mode=1; args+=("$a") ;;
    *) args+=("$a") ;;
  esac
done
((has_mode)) || args=(--mode both "${args[@]}")

if ((demo)); then
  exec .venv/bin/python demo.py "${args[@]}"
fi
exec .venv/bin/python modalix_batch_upgrade.py "${args[@]}"
