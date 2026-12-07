#!/usr/bin/env bash
set -eu

cd -- "$(dirname -- "$0")"
compose=(docker compose -f compose.yaml -f compose.server.yaml)

"${compose[@]}" stop
git pull --ff-only
"${compose[@]}" up -d --build
