#!/bin/bash
# rollback_d.sh <N> [why]: the config and the code as they were before deploy N (data/config.toml.bak-dN,
# /tmp/sigcup_code_before_dN.tgz), the engine restarted, one line in deploys.log. Run right after N's failed watch.
set -e
N=$1
WHY=${2:-its watch}
cd /opt/sigcup
[ -f data/config.toml.bak-d$N ] || { echo "no config backup for deploy $N"; exit 2; }
cp -p config.toml data/config.toml.rolledback-d$N
cp -p data/config.toml.bak-d$N config.toml
if [ -f /tmp/sigcup_code_before_d$N.tgz ]; then
  tar -xzf /tmp/sigcup_code_before_d$N.tgz -C /opt/sigcup
  chown -R sigcup:sigcup /opt/sigcup/sigcup /opt/sigcup/tools /opt/sigcup/deploy
fi
systemctl restart sigcup-engine
sleep 12
systemctl is-active sigcup-engine sigcup-sniper sigcup-realtime
echo "$(TZ=America/Chicago date "+%Y-%m-%d %H:%M CT") | ROLLBACK of deploy $N ($WHY): the config and the code as before it (data/config.toml.bak-d$N, /tmp/sigcup_code_before_d$N.tgz), engine restarted" >> data/reports/deploys.log
date -d "$(systemctl show sigcup-engine -p ActiveEnterTimestamp --value)" +%s > /tmp/rollback_d${N}_epoch.txt
echo rolled-back
