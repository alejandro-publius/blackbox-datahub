#!/usr/bin/env bash
# Local Quickstart only. The Python helper uses the pinned SDK with a private .env.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."

uv run --frozen python -m blackbox.datahub.quickstart
# Reload settings after the local token is in place.
uv run --frozen python -m blackbox.datahub.ingest
