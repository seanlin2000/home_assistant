#!/bin/bash
# Build .venv-impersonate, the environment of the sandboxed curl_cffi helper (impersonate/fetch_helper.py), if it is missing or older than
# impersonate/requirements.txt allows.
# Usage: scripts/impersonate_env.sh [--upgrade]
#
# The environment is not in uv.lock: curl_cffi follows Chrome's fingerprint, so a bot check upgrades it on its own (utils/impersonate_utils.py),
# taking only releases a week old so a bad release can be noticed and pulled first. Without --upgrade an installed curl_cffi that meets the floor
# is kept. services.sh install and a deploy that changes the floor run this.

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
ENVIRONMENT="$PROJECT_DIR/.venv-impersonate"
REQUIREMENTS="$PROJECT_DIR/impersonate/requirements.txt"
IMPERSONATE_COOLDOWN="${IMPERSONATE_COOLDOWN:-7 days}"

cd "$PROJECT_DIR"
[[ -x "$ENVIRONMENT/bin/python" ]] || uv venv --quiet "$ENVIRONMENT"
upgrade=()
[[ "${1:-}" == "--upgrade" ]] && upgrade=(--upgrade-package curl-cffi)
uv pip install --quiet --python "$ENVIRONMENT/bin/python" --exclude-newer "$IMPERSONATE_COOLDOWN" -r "$REQUIREMENTS" ${upgrade[@]+"${upgrade[@]}"}
# The same iCloud hidden-flag guard as scripts/dev_setup.sh.
chflags -R nohidden "$ENVIRONMENT"
