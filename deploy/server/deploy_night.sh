#!/bin/bash
# After 00:30 CT: deploy_night.sh <N> [tgz]  - config edit /tmp/cfg_d<N>.py, the code tarball when given (installed once,
# with deploy 162), the engine restart, the deploys.log line from /tmp/logline_d<N>.txt. One deploy at a time.
set -e
N=$1
TGZ=$2
cd /opt/sigcup
cp -p config.toml data/config.toml.bak-d$N
if [ -n "$TGZ" ]; then
  tar -czf /tmp/sigcup_code_before_d$N.tgz --exclude=__pycache__ sigcup tools deploy
  tar -xzf $TGZ -C /opt/sigcup
  chown -R sigcup:sigcup /opt/sigcup/sigcup /opt/sigcup/tools /opt/sigcup/deploy
fi
/opt/sigcup/.venv/bin/python /tmp/cfg_d$N.py /opt/sigcup/config.toml
grep -cE "$(cat /tmp/grep_d$N.txt)" config.toml
systemctl restart sigcup-engine
sleep 12
systemctl is-active sigcup-engine sigcup-sniper sigcup-realtime
echo "$(TZ=America/Chicago date "+%Y-%m-%d %H:%M CT") | $(cat /tmp/logline_d$N.txt)" >> data/reports/deploys.log
echo deployed
