#!/usr/bin/env bash
# 本地调试用启停脚本（生产建议用 systemd）
set -euo pipefail
cd "$(dirname "$0")"
PIDFILE=.bridge.pid

case "${1:-start}" in
  start)
    if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
      echo "already running: $(cat "$PIDFILE")"; exit 0
    fi
    setsid ./.venv/bin/python -m bili_onebot_bridge -c config.toml \
      < /dev/null > bridge.log 2>&1 &
    echo $! > "$PIDFILE"
    sleep 3
    echo "started pid=$(cat "$PIDFILE")"
    ;;
  stop)
    if [ -f "$PIDFILE" ]; then
      kill "$(cat "$PIDFILE")" 2>/dev/null || true
      rm -f "$PIDFILE"
      echo stopped
    else
      echo "no pidfile"
    fi
    ;;
  restart)
    "$0" stop; sleep 1; "$0" start
    ;;
  *)
    echo "usage: $0 {start|stop|restart}"; exit 1
    ;;
esac
