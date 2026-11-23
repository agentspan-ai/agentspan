#!/bin/sh
# Keeps the on-call listener running: it exits on purpose when its tool workers die.
cd "$(dirname "$0")/.." || exit 1
set -a; . ./.env; set +a
while true; do
  PYTHONPATH=src .venv/bin/python -m oncall_agent.main --loop
  echo "listener exited ($?), restarting in 5s" >&2
  sleep 5
done
