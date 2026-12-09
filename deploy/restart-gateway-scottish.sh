#!/bin/bash
# Restart ONLY the Scottish Looser gateway (user claudevaska, display :12, API :4003, tmux scottish-gw).
# 2026-12-09: the partition account is trading-visible only to its own IBKR user, so it has its own
# gateway. Needs an IB Key tap for claudevaska on Rain's phone (unless the token re-auth still holds).
# The options (:4002) and portfolio (:7496) gateways and the trader are untouched.
set -u
SETTINGS=/home/rain/ibgateway-settings/scottish
echo "=== Stopping scottish gateway (:4003) ==="
tmux kill-session -t scottish-gw 2>/dev/null
for pid in $(pgrep -f "ibcstart.sh.*tws-settings-path=${SETTINGS}"); do kill "$pid" 2>/dev/null; done
for pid in $(pgrep -f "java.*jtsConfigDir=${SETTINGS}"); do kill "$pid" 2>/dev/null; done
sleep 4
for pid in $(pgrep -f "java.*jtsConfigDir=${SETTINGS}"); do kill -9 "$pid" 2>/dev/null; done
sleep 2
if ss -ltn 2>/dev/null | grep -q ":4003 "; then
  echo "!!! :4003 still listening — old gateway did not die; check: pgrep -af jtsConfigDir=${SETTINGS}"
  exit 1
fi
if grep -q "^IbPassword=CHANGE_ME" /home/rain/ibc-config/config-scottish.ini 2>/dev/null; then
  echo "!!! ~/ibc-config/config-scottish.ini still has the placeholder password — set IbPassword first (nano in a terminal)"
  exit 1
fi
echo "=== Starting scottish gateway (claudevaska / Scottish partition / :4003) ==="
tmux new-session -d -s scottish-gw '~/start-gateway-scottish.sh'
t=0
while [ "$t" -lt 120 ]; do
  if ss -ltn 2>/dev/null | grep -q ":4003 "; then
    echo "    scottish: logged in without 2FA (token re-auth) — :4003 is up"; break
  fi
  if DISPLAY=:12 xdotool search --name "Second Factor" >/dev/null 2>&1; then
    echo ">>> APPROVE IB KEY ON YOUR PHONE for the SCOTTISH gateway (user claudevaska) NOW — push sent (${t}s after launch) <<<"; break
  fi
  sleep 2; t=$(( t + 2 ))
done
[ "$t" -ge 120 ] && echo "    scottish: no 2FA dialog and :4003 not up after 120s — check: tmux a -t scottish-gw"
echo ""
echo "When :4003 is up:  .venv/bin/python scripts/scottish_probe.py   (read-only pre-flight)"
echo "Then, armed:       deploy/restart-scottish.sh"
