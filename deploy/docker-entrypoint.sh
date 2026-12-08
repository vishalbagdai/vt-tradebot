#!/bin/sh
# The portal keeps its runtime state in the project root (app/paths.py). In a container that root is part of the
# image, so every state file is linked into the persistent volume $STATE_DIR before the app starts.
set -e
STATE_DIR="${STATE_DIR:-/app/state}"
mkdir -p "$STATE_DIR"

for f in .env commands.json trade_control_state.json \
         spx_condor.db spx_strategy_settings.json \
         momentum_scaling.db momentum_strategy_settings.json \
         builder.db builder_settings.json \
         framework.db mysql_pending.jsonl mysql_failed.jsonl; do
    ln -sfn "$STATE_DIR/$f" "/app/$f"
done
for d in logs reports data; do
    mkdir -p "$STATE_DIR/$d"
    rm -rf "/app/$d"
    ln -sfn "$STATE_DIR/$d" "/app/$d"
done

exec "$@"
