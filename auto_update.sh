#!/bin/bash
# auto_update.sh — cron entry point (every 15 minutes, set up by install.sh).
# All update logic lives in update.sh: lock, local-edit check, test gate,
# restart health check and rollback. This wrapper only adds the log file.
set -euo pipefail

BOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec bash "$BOT_DIR/update.sh" >> "$BOT_DIR/auto_update.log" 2>&1
