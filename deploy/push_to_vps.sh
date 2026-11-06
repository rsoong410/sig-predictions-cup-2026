#!/usr/bin/env bash
# Copy this project to a VPS and run the installer there. Works from Git Bash on Windows.
#
#   bash deploy/push_to_vps.sh user@vps-host            # code + config.toml + mapping, then install
#   bash deploy/push_to_vps.sh user@vps-host --with-db  # also copy data/sigcup.db (observe history so far)
#
# The API key is NOT copied from config.toml if you keep it in /etc/sigcup/env on the VPS;
# if config.toml contains it, it travels over ssh (encrypted) and lands chmod 600-owned by sigcup.
set -euo pipefail
HOST="${1:?usage: push_to_vps.sh user@host [--with-db]}"
WITH_DB="${2:-}"
cd "$(dirname "$0")/.."
if grep -Eq '^[[:space:]]*live[[:space:]]*=[[:space:]]*true' config.toml 2>/dev/null; then
  echo "WARNING: config.toml has trading.live = true (did you forget to set it back after a manual trade?)."
  echo "         The VM engine stays paper unless SIGCUP_ENGINE_FLAGS=--live is set in /etc/sigcup/env,"
  echo "         but TUI/canary runs on the VM would send real orders."
  read -r -p "Push anyway? [y/N] " ans
  [[ "$ans" == "y" || "$ans" == "Y" ]] || { echo "aborted"; exit 1; }
fi
EXCL=(--exclude=.venv --exclude=.git --exclude=.claude --exclude=__pycache__ --exclude=.pytest_cache --exclude='*.egg-info' --exclude=docs/sources --exclude='data/raw.db*')
if [[ "$WITH_DB" != "--with-db" ]]; then EXCL+=(--exclude='data/sigcup.db*'); fi
if [[ "$WITH_DB" == "--with-db" ]]; then
  echo "NOTE: --with-db copies data/sigcup.db as-is; stop the laptop's observe/kalshi/engine first for a clean copy."
fi
echo "packing ..."
tar "${EXCL[@]}" -czf /tmp/sigcup_push.tgz .
echo "copying to $HOST ..."
scp /tmp/sigcup_push.tgz "$HOST:/tmp/sigcup_push.tgz"
ssh -t "$HOST" 'sudo mkdir -p /opt/sigcup && sudo tar -xzf /tmp/sigcup_push.tgz -C /opt/sigcup && sudo bash /opt/sigcup/deploy/install.sh'
rm -f /tmp/sigcup_push.tgz
