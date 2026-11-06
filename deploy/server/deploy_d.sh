#!/bin/bash
# deploy_d.sh <N> <tgz>: one deploy (10-05 orders) - checks that every file it needs is on the server before anything
# changes, then /tmp/deploy_night.sh (config backup, the code before it saved, the tarball, the config edit, the grep
# count, the engine restart, the deploys.log line) and the restart epoch for the watch.
N=$1
TGZ=$2
for f in $TGZ /tmp/cfg_d$N.py /tmp/grep_d$N.txt /tmp/logline_d$N.txt /tmp/deploy_night.sh; do
  [ -s $f ] || { echo "MISSING $f - nothing deployed"; exit 3; }
done
bash /tmp/deploy_night.sh $N $TGZ > /tmp/deploy_d$N.out 2>&1
RC=$?
cat /tmp/deploy_d$N.out
date -d "$(systemctl show sigcup-engine -p ActiveEnterTimestamp --value)" +%s > /tmp/d${N}_epoch.txt
echo "deploy $N rc=$RC restart epoch $(cat /tmp/d${N}_epoch.txt) ($(TZ=America/Chicago date -d @$(cat /tmp/d${N}_epoch.txt) +%H:%M:%S) CT)"
echo DEPLOY_DONE rc=$RC
