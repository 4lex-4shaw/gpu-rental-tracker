#!/usr/bin/env bash
# Self-heal + idempotent daily collection. Safe to run any number of times.
#  - recreates .venv from requirements.txt if missing/stale (box restores drop .venv unless whitelisted)
#  - ensures cron is installed, running, and has our entries
#  - ensures headless Chrome is available
#  - runs today's collection if not already done (run_collect.py skips sources already ok today)
# Usage: guard.sh [--collect-if-due] [--no-collect]
set -uo pipefail
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
ROOT=/workspace/nvda
LOG=$ROOT/logs/guard.log
mkdir -p "$ROOT/logs"
exec >>"$LOG" 2>&1
echo "=== guard $(date -Is) args=$*"
cd "$ROOT"

# 1) sandignore whitelist (append-only)
grep -qx '!nvda/.venv/' /workspace/.sandignore 2>/dev/null || { echo '!nvda/.venv/' >> /workspace/.sandignore; echo "added sandignore entry"; }

# 2) venv
python3 - <<'PY'
import sys; sys.path.insert(0, "/workspace/nvda")
from pathlib import Path
import venv_bootstrap, os
os.environ["VENV_BOOTSTRAP_REEXEC"] = "1"   # create/install only, don't re-exec
venv_bootstrap.ensure_venv(Path("/workspace/nvda"), [])
print("venv ok")
PY

# 3) cron
if [ ! -x /usr/sbin/cron ]; then
  echo "cron missing -> installing"; sudo -n apt-get update -qq && sudo -n DEBIAN_FRONTEND=noninteractive apt-get install -y -qq cron
fi
if ! pgrep -x cron >/dev/null 2>&1; then
  # box restores can drop /run (and the /var/run symlink); cron needs it for crond.pid.
  # `service cron start` returns 0 even on failure, so verify with pgrep instead.
  [ -d /run ] || sudo -n mkdir -p /run
  [ -e /var/run ] || sudo -n ln -s /run /var/run
  echo "starting cron"; sudo -n service cron start || true
  sleep 1
  pgrep -x cron >/dev/null 2>&1 || { echo "service start failed; running cron directly"; sudo -n cron; sleep 1; }
  if pgrep -x cron >/dev/null 2>&1; then echo "cron running pid=$(pgrep -x cron | tr '\n' ' ')"; else echo "ERROR: cron still not running"; fi
fi
CRON_TAG="# nvda-gpu-tracker"
WANT="CRON_TZ=America/New_York
5 6 * * * /workspace/nvda/guard.sh --collect-if-due $CRON_TAG
35 * * * * /workspace/nvda/guard.sh --collect-if-due $CRON_TAG
@reboot sleep 120 && /workspace/nvda/guard.sh --collect-if-due $CRON_TAG"
CUR=$(crontab -l 2>/dev/null || true)
if ! echo "$CUR" | grep -q "guard.sh --collect-if-due"; then
  echo "installing crontab entries"
  { echo "$CUR" | grep -v "$CRON_TAG" | grep -v '^CRON_TZ=America/New_York$'; echo "$WANT"; } | sed '/^$/d' | crontab -
fi

# 4) headless chrome
command -v google-chrome >/dev/null 2>&1 || echo "WARN: google-chrome missing; headless sources (vultr, latitude, getdeploying) will fail"

# 5) collection if due (after 06:00 ET, once per day; run_collect skips sources already ok today)
if [[ "${1:-}" == "--collect-if-due" ]]; then
  H=$(TZ=America/New_York date +%H)
  if (( 10#$H >= 6 )); then
    timeout 1800 "$ROOT/.venv/bin/python" "$ROOT/run_collect.py" | tail -3
  else
    echo "before 06:00 ET; skip collection"
  fi
fi
echo "=== guard done $(date -Is)"
