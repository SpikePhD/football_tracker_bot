#!/bin/bash
# Managed update entry point (marco_van_botten_update.service, started by the
# dashboard and by !update). It runs outside both application services, so it
# can restart them and then check the bot stays up. update.sh does the work.
set -euo pipefail

BOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RESTART_DASHBOARD=1 FORCE_RESTART="${FORCE_RESTART:-0}" exec bash "$BOT_DIR/update.sh"
