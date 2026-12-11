#!/bin/bash
# Restart ONLY the Rumor process (python -m src.rumor.main). Exact tmux target "=rumor" (never prefix-match).
# The trader, the gateways, Scottish and the options account are untouched.
tmux kill-session -t =rumor 2>/dev/null
sleep 1
tmux new-session -d -s rumor 'cd ~/automatic_option_trader && source .venv/bin/activate && python -m src.rumor.main'
tmux pipe-pane -t rumor:0 'cat >> /home/rain/automatic_option_trader/logs/rumor-console.log'   # pane target ("=rumor" alone fails: can't find pane)
echo "rumor relaunched — wait ~20 s, then check http://127.0.0.1:8080/rumor (or: tail logs/rumor.log)"
