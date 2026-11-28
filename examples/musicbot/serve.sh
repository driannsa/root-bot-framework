#!/bin/bash
cd "$(dirname "$0")/../.."
if [ -f .env ]; then
    set -a
    . ./.env
    set +a
fi
exec .venv/bin/python -m examples.musicbot.musicbot serve
