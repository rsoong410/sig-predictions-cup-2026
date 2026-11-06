#!/usr/bin/env bash
# One-command install on a small Linux VPS (Ubuntu 24.04 / Debian 12: Python >= 3.11).
#
#   sudo bash deploy/install.sh                # observe + kalshi poller enabled; engine and sniper installed but OFF
#   sudo bash deploy/install.sh --enable-engine   # also start the strategy engine (still paper unless live=true)
#   sudo bash deploy/install.sh --enable-sniper   # also start the realtime sniper (paper unless --live, see unit)
#
# Layout: code in /opt/sigcup, venv in /opt/sigcup/.venv, state in /opt/sigcup/data,
# secrets in /etc/sigcup/env (SIGCUP_API_KEY=...), services run as user "sigcup".
set -euo pipefail

ENABLE_ENGINE=0
ENABLE_SNIPER=0
for a in "$@"; do
  case "$a" in
    --enable-engine) ENABLE_ENGINE=1 ;;
    --enable-sniper) ENABLE_SNIPER=1 ;;
    *) echo "unknown option $a"; exit 2 ;;
  esac
done

if [[ $EUID -ne 0 ]]; then echo "run as root (sudo)"; exit 1; fi
SRC="$(cd "$(dirname "$0")/.." && pwd)"
DEST=/opt/sigcup

echo "== packages"
if command -v apt-get >/dev/null; then
  apt-get update -qq
  apt-get install -y -qq python3 python3-venv python3-pip sqlite3 ca-certificates tzdata >/dev/null
fi
PY=$(command -v python3)
"$PY" - <<'EOF'
import sys
if sys.version_info < (3, 11):
    sys.exit(f"Python >= 3.11 required, found {sys.version.split()[0]} (use Ubuntu 24.04 / Debian 12, or install python3.11)")
EOF

echo "== user and files"
id -u sigcup >/dev/null 2>&1 || useradd --system --create-home --home-dir /var/lib/sigcup --shell /usr/sbin/nologin sigcup
mkdir -p "$DEST"
if [[ "$SRC" != "$DEST" ]]; then
  tar -C "$SRC" --exclude=.venv --exclude=.git --exclude='data/*.db*' --exclude=__pycache__ -cf - . | tar -C "$DEST" -xf -
fi
mkdir -p "$DEST/data" /etc/sigcup
# Files pushed from Windows may carry CRLF; systemd and bash do not tolerate it.
find "$DEST" \( -path "$DEST/.venv" -o -path "$DEST/data" \) -prune -o \
  \( -name '*.sh' -o -name '*.service' -o -name '*.toml' -o -name '*.py' -o -name '*.csv' \) -type f \
  -exec sed -i 's/\r$//' {} +
if [[ ! -f "$DEST/config.toml" ]]; then
  cp "$DEST/config.example.toml" "$DEST/config.toml"
fi
# On the VPS the laptop blackout does not apply.
sed -i 's/^host_role = "laptop"/host_role = "vps"/' "$DEST/config.toml"
if [[ ! -f /etc/sigcup/env ]]; then
  printf '# SIGCUP_API_KEY=paste-your-tournament-key-here\n# Only when YOU decide the engine trades live (also needs live = true in config.toml), uncomment:\n# SIGCUP_ENGINE_FLAGS=--live\n# Only when YOU decide the realtime sniper takes live (see deploy/sigcup-sniper.service), uncomment:\n# SIGCUP_SNIPER_FLAGS=--live\n' > /etc/sigcup/env
fi
chmod 600 /etc/sigcup/env
chown -R sigcup:sigcup "$DEST"
chmod 600 "$DEST/config.toml"   # may contain the API key

echo "== operator shortcuts (handy from a phone SSH app)"
cat > /usr/local/bin/sigcup <<'EOS'
#!/usr/bin/env bash
# run any sigcup command as the service user with the VPS config, e.g.: sigcup status
set -a; [ -r /etc/sigcup/env ] && . /etc/sigcup/env; set +a
exec sudo -E -u sigcup /opt/sigcup/.venv/bin/python -m sigcup --config /opt/sigcup/config.toml "$@"
EOS
cat > /usr/local/bin/sigcup-status <<'EOS'
#!/usr/bin/env bash
exec /usr/local/bin/sigcup status
EOS
cat > /usr/local/bin/sigcup-stop <<'EOS'
#!/usr/bin/env bash
# kill switch: the engine cancels resting orders and stops sending within one loop
exec /usr/local/bin/sigcup stop --reason "${*:-manual stop}"
EOS
cat > /usr/local/bin/sigcup-resume <<'EOS'
#!/usr/bin/env bash
exec /usr/local/bin/sigcup resume
EOS
cat > /usr/local/bin/sigcup-latest <<'EOS'
#!/usr/bin/env bash
# the newest digest (written every 2 hours and at 07:28 CT by sigcup-digest*.timer)
cat /opt/sigcup/data/reports/latest.txt 2>/dev/null || echo "no digest yet (sigcup digest prints one now)"
EOS
chmod 755 /usr/local/bin/sigcup /usr/local/bin/sigcup-status /usr/local/bin/sigcup-stop /usr/local/bin/sigcup-resume \
  /usr/local/bin/sigcup-latest

echo "== virtualenv"
sudo -u sigcup "$PY" -m venv "$DEST/.venv"
sudo -u sigcup "$DEST/.venv/bin/pip" install -q --upgrade pip
sudo -u sigcup "$DEST/.venv/bin/pip" install -q -e "$DEST[kalshi-auth]"  # cryptography: signs Kalshi GETs
sudo -u sigcup "$DEST/.venv/bin/pip" install -q pytest

echo "== tests"
(cd "$DEST" && sudo -u sigcup "$DEST/.venv/bin/python" -m pytest -q tests) || { echo "TESTS FAILED: not starting services"; exit 1; }

echo "== Kalshi read-only key"
# Kept outside config.toml on the VPS (the pushed config carries the laptop's path); env wins over the file.
if [[ -f /etc/sigcup/kalshi_private_key.pem ]]; then
  chown sigcup:sigcup /etc/sigcup/kalshi_private_key.pem
  chmod 600 /etc/sigcup/kalshi_private_key.pem
  grep -q '^SIGCUP_KALSHI_PRIVATE_KEY_PATH=' /etc/sigcup/env || \
    echo 'SIGCUP_KALSHI_PRIVATE_KEY_PATH=/etc/sigcup/kalshi_private_key.pem' >> /etc/sigcup/env
  echo "using /etc/sigcup/kalshi_private_key.pem"
else
  echo "none at /etc/sigcup/kalshi_private_key.pem: Kalshi is read unsigned (public market data)"
fi

echo "== systemd"
for u in sigcup-observe sigcup-kalshi sigcup-engine sigcup-realtime sigcup-sniper sigcup-digest sigcup-digest-morning sigcup-flags; do
  install -m 644 "$DEST/deploy/$u.service" /etc/systemd/system/$u.service
done
for t in sigcup-digest sigcup-digest-morning sigcup-flags; do
  install -m 644 "$DEST/deploy/$t.timer" /etc/systemd/system/$t.timer
done
systemctl daemon-reload
systemctl enable --now sigcup-digest.timer sigcup-digest-morning.timer sigcup-flags.timer
# A re-push must also reload the new code in services that are already running.
systemctl try-restart sigcup-kalshi.service sigcup-observe.service sigcup-engine.service sigcup-realtime.service sigcup-sniper.service 2>/dev/null || true
systemctl enable --now sigcup-kalshi.service sigcup-observe.service
if [[ $ENABLE_ENGINE -eq 1 ]]; then
  systemctl enable --now sigcup-engine.service
elif ! systemctl is-enabled --quiet sigcup-engine.service 2>/dev/null; then
  systemctl disable --now sigcup-engine.service 2>/dev/null || true  # a re-push leaves an enabled engine running
fi
if [[ $ENABLE_SNIPER -eq 1 ]]; then
  systemctl enable --now sigcup-sniper.service
elif ! systemctl is-enabled --quiet sigcup-sniper.service 2>/dev/null; then
  systemctl disable --now sigcup-sniper.service 2>/dev/null || true  # installed, not enabled: off unless you enable it
fi

cat <<EOF

Installed.
  1. Key: put SIGCUP_API_KEY=... in /etc/sigcup/env (or keep it in $DEST/config.toml), then
          sudo systemctl restart sigcup-observe sigcup-kalshi
  2. Status:       sigcup-status            (any command: sigcup <cmd>, e.g. sigcup report)
     Logs:         journalctl -u sigcup-observe -f    (also sigcup-kalshi, sigcup-engine)
  3. Engine (paper):  sudo systemctl enable --now sigcup-engine
     LIVE needs BOTH trading.live = true in $DEST/config.toml AND SIGCUP_ENGINE_FLAGS=--live
     in /etc/sigcup/env, then a restart of sigcup-engine (docs/VPS.md section 5).
  4. Realtime sniper (paper; installed, not enabled):  sudo systemctl enable --now sigcup-sniper
     LIVE: docs/VPS.md section 9 (config flags, write shares, SIGCUP_SNIPER_FLAGS=--live).
  5. Kill switch:  sigcup-stop      (resume: sigcup-resume)
  6. Clock check:  timedatectl      (order expiries rely on an NTP-synced clock)
EOF
