#!/bin/bash
# Restart ONLY the Scottish Looser (python -m src.scottish.main) — the trader, the gateways and
# the options account are untouched. Own tmux session "scottish", own console log.
tmux kill-session -t scottish 2>/dev/null
sleep 1
tmux new-session -d -s scottish 'cd ~/automatic_option_trader && source .venv/bin/activate && python -m src.scottish.main'
tmux pipe-pane -t scottish 'cat >> /home/rain/automatic_option_trader/logs/scottish-console.log'
echo "scottish relaunched — wait ~30 s, then check http://127.0.0.1:8080/scottish (or: tail logs/scottish.log)"
