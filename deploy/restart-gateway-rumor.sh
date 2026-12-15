#!/bin/bash
# Restart ONLY the Rumor gateway (its own IBKR user, display :13, API :4004, tmux rumor-gw).
# 2026-12-15: the Rumor partition (like the Scottish one) is trading-visible only to its own IBKR user, so it has its own
# gateway. Needs an IB Key tap for the Rumor user on Rain's phone (unless the token re-auth still holds).
# The options (:4002), portfolio (:7496) and Scottish (:4003) gateways and the traders are untouched.
set -u
SETTINGS=/home/rain/ibgateway-settings/rumor
echo "=== Stopping rumor gateway (:4004) ==="
tmux kill-session -t rumor-gw 2>/dev/null
for pid in $(pgrep -f "ibcstart.sh.*tws-settings-path=${SETTINGS}"); do kill "$pid" 2>/dev/null; done
for pid in $(pgrep -f "java.*jtsConfigDir=${SETTINGS}"); do kill "$pid" 2>/dev/null; done
sleep 4
for pid in $(pgrep -f "java.*jtsConfigDir=${SETTINGS}"); do kill -9 "$pid" 2>/dev/null; done
sleep 2
if ss -ltn 2>/dev/null | grep -q ":4004 "; then
  echo "!!! :4004 still listening — old gateway did not die; check: pgrep -af jtsConfigDir=${SETTINGS}"
  exit 1
fi
if [ -f /home/rain/ibc-config/rumor-gw.hold ]; then
  echo "!!! ~/ibc-config/rumor-gw.hold exists (IBKR refused the login 2026-12-15: user not activated) — when IBKR confirms activation: rm ~/ibc-config/rumor-gw.hold"
  exit 1
fi
if grep -q "^IbPassword=CHANGE_ME" /home/rain/ibc-config/config-rumor.ini 2>/dev/null; then
  echo "!!! ~/ibc-config/config-rumor.ini still has the placeholder password — set IbPassword first (nano in a terminal)"
  exit 1
fi
echo "=== Starting rumor gateway (Rumor user / Rumor partition / :4004) ==="
tmux new-session -d -s rumor-gw '~/start-gateway-rumor.sh'
t=0
while [ "$t" -lt 120 ]; do
  if ss -ltn 2>/dev/null | grep -q ":4004 "; then
    echo "    rumor: logged in without 2FA (token re-auth) — :4004 is up"; break
  fi
  if DISPLAY=:13 xdotool search --name "Second Factor" >/dev/null 2>&1; then
    echo ">>> APPROVE IB KEY ON YOUR PHONE for the RUMOR gateway (the Rumor user) NOW — push sent (${t}s after launch) <<<"; break
  fi
  sleep 2; t=$(( t + 2 ))
done
[ "$t" -ge 120 ] && echo "    rumor: no 2FA dialog and :4004 not up after 120s — check: tmux a -t rumor-gw"
echo ""
echo "When :4004 is up:  .venv/bin/python scripts/rumor_probe.py   (read-only pre-flight)"
echo "Then (shadow):      deploy/restart-rumor.sh"
