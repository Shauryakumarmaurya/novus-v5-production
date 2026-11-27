#!/bin/bash
# Novus Flask Server Launcher — called by launchd

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_DIR"

# Load .env silently (ignore errors)
if [ -f "$REPO_DIR/.env" ]; then
    while IFS='=' read -r key value; do
        [[ "$key" =~ ^#.*$ || -z "$key" ]] && continue
        export "$key"="$value"
    done < "$REPO_DIR/.env"
fi

export OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES
export GRPC_ENABLE_FORK_SUPPORT=1
export PATH="$REPO_DIR/venv/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
export HOME="${HOME:-$(eval echo ~)}"

exec "$REPO_DIR/venv/bin/python3" app.py
